"""在隔离的本机集群上运行集成检查，并记录每一步的验证证据。"""
import io
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock, Thread
from time import sleep
from uuid import uuid4

from .common import ROOT


CHECKS = (
    ("crud", "向量与元数据增删改查",
     "新增后按 ID 读到原始数据。修改后读到记录 3 的新向量 [0, 0, 0] 和元数据 updated。删除记录 4 后读取返回 HTTP 404。"),
    ("timeout", "请求超时",
     "让一个端口接受连接但不响应。内部 RPC 设置 250 ms 超时，应在 200 ms 至 3 秒内结束并报告 503。"),
    ("duplicate", "重复请求",
     "同一幂等键和相同请求体应得到原记录 ID 与提交版本。同一键换用不同请求体应返回 HTTP 409。"),
    ("invalid", "非法输入",
     "错误维数、余弦零向量、不支持的距离度量、非法 ID、Top-K 和探测簇数应返回 HTTP 400。"),
    ("concurrent", "并发访问",
     "6 个并发客户端发出的 18 次查询都应成功，排序均为 [3, 2]。4 次并发提交同一写入应返回同一个版本。"),
    ("failover", "节点不可达与副本接管",
     "分别停掉单个数据节点，两个分片仍应返回结果，被停节点的分片应由副本接管，排名应和停机前一致。两个节点都停时，分布式查询应返回 HTTP 503。"),
    ("restart", "协调节点重启恢复",
     "协调节点重启后应补齐仅写入一个节点的待提交版本。按 ID 应能读到恢复的向量 [7, 7, 7] 和原有记录的元数据。"),
)


def report(state="idle"):
    return {"state": state, "checks": [
        {"id": key, "name": label, "expected": expected, "state": "waiting", "detail": "", "observations": []}
        for key, label, expected in CHECKS
    ]}


def write_report(folder, value):
    """先写完整的临时文件，再替换报告，让轮询只读到完整的 JSON。"""
    target = folder / "report.json"
    staged = target.with_suffix(".part")
    staged.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    for attempt in range(10):
        try:
            staged.replace(target)
            return
        except PermissionError as exc:
            # Windows 上，网页正在读取旧报告时可能短暂阻止替换。
            # 等文件句柄关闭后重试，持续失败则交给测试运行器报告错误。
            if getattr(exc, "winerror", None) not in (5, 32) or attempt == 9:
                raise
            sleep(0.025)


def mark_failed(current, error):
    current.update(state="failed", error=error, finished_at=datetime.now(timezone.utc).isoformat())
    for item in current["checks"]:
        if item.get("state") == "running":
            item.update(state="failed", detail=error)


class SystemChecks:
    def __init__(self, folder):
        self.root = folder / "system-checks"
        self.lock = Lock()
        self.worker = None

    def status(self):
        marker = self.root / "latest"
        if marker.is_file():
            run_id = marker.read_text(encoding="ascii").strip()
            if re.fullmatch(r"[0-9a-f]{32}", run_id):
                result = self.root / run_id / "report.json"
                if result.is_file():
                    current = json.loads(result.read_text(encoding="utf-8"))
                    if current["state"] == "running":
                        started = datetime.fromisoformat(current["started_at"])
                        if (datetime.now(timezone.utc) - started).total_seconds() > 180:
                            mark_failed(current, "测试进程未完成，可重新运行检查。")
                    return current
        return report()

    def start(self):
        with self.lock:
            if self.worker and self.worker.is_alive():
                return self.status()
            folder = self.root / uuid4().hex
            folder.mkdir(parents=True)
            initial = report("running")
            initial["run_id"] = folder.name
            initial["started_at"] = datetime.now(timezone.utc).isoformat()
            write_report(folder, initial)
            (self.root / "latest").write_text(folder.name, encoding="ascii")
            self.worker = Thread(target=self.run, args=(folder,), daemon=True)
            self.worker.start()
            return initial

    def run(self, folder):
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        error = None
        try:
            with (folder / "runner.log").open("wb") as log:
                completed = subprocess.run(
                    [sys.executable, "-m", "vectorlab.system_checks", str(folder)], cwd=ROOT,
                    stdout=log, stderr=subprocess.STDOUT, timeout=150, creationflags=flags,
                )
                if completed.returncode:
                    error = "测试进程未能完成"
        except subprocess.TimeoutExpired:
            error = "测试运行超过 150 秒"
        except OSError as exc:
            error = f"无法启动测试进程 · {exc}"

        if error:
            for cfg in folder.glob("cluster-*/config.json"):
                try:
                    subprocess.run([sys.executable, str(ROOT / "manage.py"), "--config", str(cfg), "stop"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=25, creationflags=flags)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            current = json.loads((folder / "report.json").read_text(encoding="utf-8"))
            if current["state"] == "running":
                mark_failed(current, error)
                log_path = folder / "runner.log"
                if log_path.is_file():
                    current["output"] = log_path.read_text(encoding="utf-8", errors="replace")
                write_report(folder, current)


def run_checks(folder):
    import unittest

    from tests.test_cluster import ClusterTest

    current = json.loads((folder / "report.json").read_text(encoding="utf-8"))
    # 网页服务可能仍是旧版进程。用当前格式初始化检查项，兼容旧版生成的报告。
    current["checks"] = report()["checks"]
    by_id = {item["id"]: item for item in current["checks"]}
    lock = Lock()

    def checkpoint(event):
        with lock:
            action = event["type"]
            if action == "environment":
                current["environment"] = {key: value for key, value in event.items() if key != "type"}
            else:
                item = by_id[event["check"]]
                if action == "check":
                    if event["state"] == "running":
                        for other in by_id.values():
                            if other["state"] == "running":
                                other["state"] = "waiting"
                    item["state"] = event["state"]
                    if event["state"] == "passed":
                        item["detail"] = event["detail"]
                else:
                    observation = {key: event[key] for key in ("label", "kind", "request", "actual")}
                    item["observations"].append(observation)
                    if item["id"] == "concurrent" and observation["kind"] == "http":
                        # 并发测试期间先把证据留在内存，避免写报告影响并发请求的发出。
                        return
            write_report(folder, current)

    class EvidenceTest(ClusterTest):
        scratch_root = folder
        reporter = staticmethod(checkpoint)

    stream = io.StringIO()
    suite = unittest.TestSuite(EvidenceTest(name) for name in (
        "test_rpc_times_out_if_peer_does_not_respond",
        "test_crud_failover_and_restart",
        "test_equal_l2_distances_sort_by_id",
    ))
    result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
    current["output"] = stream.getvalue()
    if result.wasSuccessful() and all(item["state"] == "passed" for item in by_id.values()):
        current.update(state="passed", finished_at=datetime.now(timezone.utc).isoformat())
    else:
        mark_failed(current, "测试中有断言或操作失败，请查看实际返回值和测试输出。")
    write_report(folder, current)
    return 0 if current["state"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(run_checks(Path(sys.argv[1]).resolve()))
