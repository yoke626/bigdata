"""三个进程共用的配置、数据库连接和 HTTP 通信。"""
import contextlib
import hashlib
import hmac
import http.client
import json
import math
import os
import sqlite3
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = ROOT / "config"
DEFAULT_CONFIG = CONFIG_DIR / "news-cluster.json"
NEWS_HASH_CONFIG = CONFIG_DIR / "news-hash-cluster.json"
PAPER_CONFIG = CONFIG_DIR / "paper-cluster.json"


def config_path(path):
    """兼容原来的根目录配置名。自定义配置仍从它自己的目录解析数据路径。"""
    path = Path(path).resolve()
    if (path.parent == ROOT and not path.exists()
            and path.name in (DEFAULT_CONFIG.name, NEWS_HASH_CONFIG.name, PAPER_CONFIG.name)):
        return CONFIG_DIR / path.name
    return path


class Problem(Exception):
    """可返回给调用方的错误，带有 HTTP 状态码。"""
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def check(ok, message, status=400):
    if not ok:
        raise Problem(status, message)


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def shard_for(ident, strategy):
    """根据记录 ID 算出分片编号。相同 ID 始终落到同一个分片。"""
    if strategy == "parity":
        return ident % 2
    digest = hashlib.blake2b(ident.to_bytes(8, "big"), digest_size=1).digest()
    return digest[0] % 2


class Config:
    """从 JSON 读取端口、向量维度和数据目录。"""
    def __init__(self, path):
        self.path = config_path(path)
        data = json.loads(self.path.read_text(encoding="utf-8-sig"))
        self.port = data["coordinator"]
        self.nodes = data["nodes"]
        self.dim = data["dimension"]
        self.timeout = data["timeout_seconds"]
        self.search_timeout = data.get("search_timeout_seconds", self.timeout)
        self.news = data.get("news", False)
        self.papers = data.get("papers", False)
        self.paper_data = self.path.parent / data.get("paper_data", "data")
        supplements = data.get("paper_supplements", [])
        if not isinstance(supplements, list) or any(not isinstance(path, str) or not path for path in supplements):
            raise ValueError("paper_supplements 须为数据目录列表")
        self.paper_supplements = tuple(self.path.parent / path for path in supplements)
        self.paper_model = self.path.parent / data.get("paper_model", "models/e5-small")
        self.cpu_cores = data.get("cpu_cores", 0)
        self.compute_threads = data.get("compute_threads", 0)
        if any(type(limit) is not int or not 0 <= limit <= 64 for limit in (self.cpu_cores, self.compute_threads)):
            raise ValueError("CPU 核数和计算线程数须为 0–64 的整数")
        self.shard_strategy = data.get("shard_strategy", "parity")
        if self.shard_strategy not in ("parity", "hash"):
            raise ValueError("shard_strategy 必须是 parity 或 hash")
        if len(self.nodes) != 2 or len({self.port, *self.nodes}) != 3:
            raise ValueError("配置须提供两个数据节点，三个服务端口须互不相同")
        if not (1 <= self.dim <= 1024 and self.timeout > 0):
            raise ValueError("向量维度须在 1–1024 之间，等待时间须大于 0")
        if (type(self.search_timeout) not in (float, int) or not math.isfinite(self.search_timeout)
                or self.search_timeout <= 0):
            raise ValueError("搜索超时时间须为正数")
        if self.papers and self.news:
            raise ValueError("一个集群配置只能启用一种文本语料")
        self.folder = self.path.parent / data["data_directory"]
        self.folder.mkdir(parents=True, exist_ok=True)
        # 三个进程共用这个控制凭据。INSERT OR IGNORE 让先启动的进程生成一次即可。
        with database(self.folder / "control.db") as db:
            db.execute("CREATE TABLE IF NOT EXISTS control (id INTEGER PRIMARY KEY, token TEXT)")
            db.execute("INSERT OR IGNORE INTO control VALUES (1,?)", (os.urandom(24).hex(),))
            self.token = db.execute("SELECT token FROM control").fetchone()[0]
            db.execute(
                "CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY, dimension INTEGER)"
            )
            db.execute("INSERT OR IGNORE INTO settings VALUES (1,?)", (self.dim,))
            if db.execute("SELECT dimension FROM settings WHERE id=1").fetchone()[0] != self.dim:
                raise ValueError("此数据目录已使用其他向量维度，请为新维度配置新的 data_directory")

    def launch(self, role):
        """启动指定角色的子进程，把运行日志写到数据目录。"""
        with (self.folder / f"{role}.log").open("ab") as log:
            return subprocess.Popen(
                [
                    sys.executable,
                    "-u",
                    str(ROOT / "manage.py"),
                    "--config",
                    str(self.path),
                    "serve",
                    role,
                ],
                cwd=ROOT,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                start_new_session=(os.name != "nt"),
            )


def constrain_process(cfg):
    """在加载数值库前，为当前服务进程设置线程上限和 CPU 亲和性。"""
    if cfg.compute_threads:
        for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
                     "BLIS_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "NUMEXPR_NUM_THREADS", "RAYON_NUM_THREADS"):
            os.environ[name] = str(cfg.compute_threads)

    affinity = None
    if cfg.cpu_cores and hasattr(os, "sched_getaffinity"):
        affinity = sorted(os.sched_getaffinity(0))[:cfg.cpu_cores]
        os.sched_setaffinity(0, affinity)
    elif cfg.cpu_cores and os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.GetProcessAffinityMask.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_size_t),
                                                 ctypes.POINTER(ctypes.c_size_t)]
        kernel.SetProcessAffinityMask.argtypes = [wintypes.HANDLE, ctypes.c_size_t]
        process = kernel.GetCurrentProcess()
        allowed, system = ctypes.c_size_t(), ctypes.c_size_t()
        if not kernel.GetProcessAffinityMask(process, ctypes.byref(allowed), ctypes.byref(system)):
            raise ctypes.WinError(ctypes.get_last_error())
        affinity = [cpu for cpu in range(allowed.value.bit_length()) if allowed.value & (1 << cpu)][:cfg.cpu_cores]
        if not kernel.SetProcessAffinityMask(process, sum(1 << cpu for cpu in affinity)):
            raise ctypes.WinError(ctypes.get_last_error())

    return {"cpu_affinity": affinity, "compute_threads": cfg.compute_threads or None}


@contextlib.contextmanager
def database(path):
    """执行成功时提交，发生异常时回滚，退出时关闭连接。"""
    conn = sqlite3.connect(path, timeout=5)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def rpc(port, path, body=None, *, method=None, token=None, timeout=2):
    """通过本机 HTTP 调用另一个服务，并读取它返回的 JSON。"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Cluster-Token"] = token
    try:
        conn.request(
            method or ("GET" if body is None else "POST"),
            path,
            body=None if body is None else encode(body),
            headers=headers,
        )
        response = conn.getresponse()
        result = json.loads(response.read())
        if response.status >= 400:
            raise Problem(response.status, result.get("error", "节点请求失败"))
        return result
    except TimeoutError as exc:
        # 和连接失败一样，超时表示当前节点不可用。分片查询收到 503 后可以改读副本。
        raise Problem(503, f"端口 {port} 的服务在 {timeout:g} 秒内未响应") from exc
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise Problem(503, f"无法读取端口 {port} 的服务响应") from exc
    finally:
        conn.close()


def validate_vector(value, dim):
    check(isinstance(value, list) and len(value) == dim, f"向量必须包含 {dim} 个数值")
    check(
        all(type(x) in (int, float) and abs(x) <= 1e100 and math.isfinite(x) for x in value),
        "向量坐标必须是有限数值，绝对值不超过 1e100",
    )
    return value


def valid_id(value):
    check(type(value) is int and 0 <= value <= 9007199254740991, "ID 必须是非负安全整数")
    return value


def news_k(value):
    check(type(value) is int and 1 <= value <= 100, "快讯推荐的 K 须为 1–100 的整数")
    return value


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128


class Handler(BaseHTTPRequestHandler):
    """把 HTTP 请求交给当前进程处理，统一返回结果或错误。"""
    def dispatch(self):
        try:
            host = self.headers.get("Host", "")
            allowed = {f"{h}:{self.server.server_port}" for h in ("localhost", "127.0.0.1")}
            check(host in allowed, "仅接受本机访问", 403)
            origin = self.headers.get("Origin")
            check(origin is None or origin == f"http://{host}", "请求来源不匹配", 403)
            path = urlsplit(self.path).path
            # 数据节点接口和启停接口只允许带集群凭据的请求。
            private = self.server.internal or path.startswith("/_")
            if private:
                check(
                    hmac.compare_digest(
                        self.headers.get("X-Cluster-Token", ""), self.server.cfg.token
                    ),
                    "无效集群凭据",
                    403,
                )
            body = {}
            if self.command in ("PUT", "POST", "DELETE"):
                check(self.headers.get_content_type() == "application/json", "请求须为 JSON", 415)
                length = int(self.headers.get("Content-Length", 0))
                check(0 <= length <= 8_000_000, "请求体过大", 413)

                def invalid_constant(name):
                    raise ValueError(name)

                body = json.loads(self.rfile.read(length) or b"{}", parse_constant=invalid_constant)
                check(isinstance(body, dict), "请求体须为对象")
            if path == "/_identity" and self.command == "GET":
                result = {"role": self.server.role, "pid": os.getpid()}
            elif path == "/_stop" and self.command == "POST":
                # 先回传响应，再关服务，避免客户端把正常停机当成连接失败。
                threading.Timer(0.05, self.server.shutdown).start()
                result = {"stopping": True}
            else:
                result = self.server.app.handle(self.command, path, body, self.headers)
            if isinstance(result, tuple):
                mime, raw = result
                self.reply(200, raw, mime)
            else:
                self.reply(200, encode(result))
        except Problem as exc:
            self.reply(exc.status, encode({"error": str(exc)}))
        except TimeoutError:
            self.reply(408, encode({"error": "读取请求超时"}))
        except (ValueError, OverflowError, RecursionError):
            self.reply(400, encode({"error": "请求参数或 JSON 格式无效"}))
        except Exception:
            import traceback

            traceback.print_exc()
            self.reply(500, encode({"error": "服务内部错误，请查看进程日志"}))

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def reply(self, status, body, mime="application/json; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    do_GET = do_POST = do_PUT = do_DELETE = dispatch
