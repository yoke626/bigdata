"""用临时数据库和本机端口，启动独立进程做端到端测试。"""

import http.client
import json
import shutil
import socket
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

from vectorlab.common import ROOT, Config, Problem, database, encode, rpc, shard_for


class ClusterTest(unittest.TestCase):
    strategy = "parity"
    scratch_root = ROOT / "runtime"
    reporter = None
    active_check = None

    @classmethod
    def setUpClass(cls):
        parent = cls.scratch_root.resolve()
        parent.mkdir(parents=True, exist_ok=True)
        folder = parent / f"cluster-{cls.strategy}-{uuid4().hex}"
        folder.mkdir()
        assert folder.resolve().parent == parent
        cls.addClassCleanup(shutil.rmtree, folder, ignore_errors=True)
        with ExitStack() as stack:
            sockets = [stack.enter_context(socket.socket()) for _ in range(3)]
            for sock in sockets:
                sock.bind(("127.0.0.1", 0))
            cls.port, *nodes = [s.getsockname()[1] for s in sockets]
        path = folder / "config.json"
        path.write_bytes(
            encode(
                {
                    "coordinator": cls.port,
                    "nodes": nodes,
                    "dimension": 3,
                    "shard_strategy": cls.strategy,
                    "timeout_seconds": 0.8,
                    "data_directory": "data",
                }
            )
        )
        cls.cfg = Config(path)
        cls.manage = [sys.executable, str(ROOT / "manage.py"), "--config", str(path)]
        if cls.reporter:
            cls.reporter({"type": "environment", "coordinator": cls.port, "nodes": list(nodes),
                          "dimension": cls.cfg.dim, "strategy": cls.strategy})
        cls.addClassCleanup(cls.run_cluster, "stop")
        cls.run_cluster("start")

    @classmethod
    def run_cluster(cls, *command):
        return subprocess.run(cls.manage + list(command), check=True, capture_output=True, timeout=25)

    def begin_check(self, check):
        self.active_check = check
        if self.reporter:
            self.reporter({"type": "check", "check": check, "state": "running"})

    def observe(self, label, *, request=None, actual=None, kind="observation"):
        if self.reporter and self.active_check:
            self.reporter({"type": "trace", "check": self.active_check, "kind": kind, "label": label,
                           "request": request, "actual": actual})

    def evidence(self, check, detail):
        if self.reporter:
            self.reporter({"type": "check", "check": check, "state": "passed", "detail": detail})
        self.active_check = None

    def cluster_step(self, *command):
        self.observe("执行集群命令", request={"command": ["manage.py", *command]})
        completed = self.run_cluster(*command)
        self.observe("集群命令完成", request={"command": ["manage.py", *command]},
                     actual={"exit_code": completed.returncode, "stdout": completed.stdout.decode(errors="replace").strip()})

    def request(self, path, method="GET", body=None, key=None, expected=200, *, label=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=12)
        headers = {"Content-Type": "application/json"}
        sent = {"method": method, "path": path}
        if key:
            headers["Idempotency-Key"] = key
            sent["idempotency_key"] = key
        if body is not None:
            sent["body"] = body
        started = time.monotonic()
        try:
            conn.request(method, path, None if body is None else encode(body), headers)
            response = conn.getresponse()
            data = json.loads(response.read())
            self.observe(label or f"{method} {path}", request=sent, kind="http", actual={
                "expected_status": expected, "status": response.status,
                "elapsed_ms": round((time.monotonic() - started) * 1000, 1), "body": data,
            })
            self.assertEqual(response.status, expected, data)
            return data
        except (OSError, http.client.HTTPException, ValueError) as exc:
            self.observe(label or f"{method} {path}", request=sent, kind="http", actual={
                "error": str(exc), "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
            })
            raise
        finally:
            conn.close()

    def search(self, k=5, expected=200, *, label=None):
        return self.request("/api/search", "POST", {"vector": [0, 0, 0], "k": k}, expected=expected, label=label)

    def test_rpc_times_out_if_peer_does_not_respond(self):
        self.begin_check("timeout")
        with socket.socket() as idle_peer:
            idle_peer.bind(("127.0.0.1", 0))
            idle_peer.listen()
            peer = idle_peer.getsockname()[1]
            self.observe("启动只监听、不响应的临时端口", actual={"port": peer})
            started = time.monotonic()
            with self.assertRaises(Problem) as failure:
                rpc(peer, "/health", timeout=0.25)
            elapsed = time.monotonic() - started
        self.observe("内部调用超时",
                     request={"port": peer, "method": "GET", "path": "/health", "timeout_ms": 250},
                     actual={"rpc_error_status": failure.exception.status,
                             "elapsed_ms": round(elapsed * 1000, 1), "error": str(failure.exception)})
        self.assertEqual(failure.exception.status, 503)
        self.assertGreaterEqual(elapsed, 0.2)
        self.assertLess(elapsed, 3)
        self.evidence("timeout", f"临时端口保持无响应，内部 RPC 等待 {elapsed * 1000:.0f} ms 后结束并报告 503。")

    def test_crud_failover_and_restart(self):
        self.begin_check("crud")
        self.assertEqual(self.search()["rows"], [])
        rows = [
            {"id": i, "vector": v, "metadata": {"name": f"记录{i}"}}
            for i, v in [(2, [1, 0, 0]), (3, [0, 2, 0]), (4, [-1, 0, 0])]
        ]
        original = {row["id"]: self.request("/api/records", "POST", row, key=f"op-{row['id']}",
                                            label=f"新增记录 #{row['id']}") for row in rows}
        for row in rows:
            inserted = self.request(f"/api/records/{row['id']}", label=f"按 ID 读回新增记录 #{row['id']}")
            self.assertEqual(inserted["vector"], row["vector"])
            self.assertEqual(inserted["metadata"], row["metadata"])
        self.begin_check("duplicate")
        for row in rows:
            self.observe("首次写入回执", request={"idempotency_key": f"op-{row['id']}"}, actual=original[row["id"]])
            retry = self.request("/api/records", "POST", row, key=f"op-{row['id']}", label="使用原幂等键重发相同内容")
            self.assertEqual(original[row["id"]], retry)
        self.request("/api/records", "POST", rows[1], key="op-2", expected=409, label="使用原幂等键提交不同内容")
        self.request("/api/records", "POST", rows[0], expected=409)
        self.evidence("duplicate", "同一标识重复提交返回原版本和原记录 ID，更换内容复用标识返回 409。")
        self.begin_check("crud")
        self.assertEqual([r["id"] for r in self.search()["rows"]], [2, 4, 3])
        self.assertEqual(self.search(1)["rows"][0]["id"], 2)
        cosine = {"vector": [1, 0, 0], "k": 3, "metric": "cosine"}
        expected_cosine = [(2, 0.0), (3, 1.0), (4, 2.0)]
        for mode in ("exact", "single", "ivf"):
            ranked = self.request("/api/search", "POST", {**cosine, "mode": mode})
            self.assertEqual([(row["id"], row["distance"]) for row in ranked["rows"]], expected_cosine)
        self.begin_check("invalid")
        self.request("/api/search", "POST", {**cosine, "vector": [0, 0, 0]}, expected=400)
        self.request("/api/search", "POST", {**cosine, "metric": "unknown"}, expected=400)
        self.search(0, 400)
        self.request("/api/search", "POST", {"vector": [1], "k": 1}, expected=400)
        self.request("/api/records", "POST", {"id": True, "vector": [0, 0, 0]}, expected=400)
        ivf_query = {"vector": [0, 0, 0], "k": 5, "mode": "ivf", "nprobe": 1}
        self.request("/api/search", "POST", {**ivf_query, "nprobe": 0}, expected=400)
        self.evidence("invalid", "错误的向量维数、距离度量、记录 ID、Top-K 和探测簇数均返回 400。")
        self.begin_check("crud")
        initial = self.request("/api/search", "POST", ivf_query)
        self.assertEqual([row["id"] for row in initial["rows"]], [2, 4, 3])
        before_edit = self.request("/api/records/3", label="修改前读取记录 #3")
        self.assertEqual(before_edit["vector"], rows[1]["vector"])
        self.request(
            "/api/records/3", "PUT", {"vector": [0, 0, 0], "metadata": {"name": "updated"}}, label="修改记录 #3"
        )
        self.assertEqual(self.search(1)["rows"][0]["metadata"]["name"], "updated")
        updated = self.request("/api/search", "POST", ivf_query)
        self.assertEqual([row["id"] for row in updated["rows"]], [3, 2, 4])
        self.assertEqual(updated["rows"][0]["metadata"]["name"], "updated")
        actual = self.request("/api/records/3", label="修改后读取记录 #3")
        self.assertEqual(actual["vector"], [0, 0, 0])
        self.assertEqual(actual["metadata"], {"name": "updated"})
        self.request("/api/records/4", "DELETE", {}, label="删除记录 #4")
        self.request("/api/records/4", expected=404, label="删除后再次读取记录 #4")
        local_query = {"vector": [0, 0, 0], "k": 5, "mode": "single"}
        local = self.request("/api/search", "POST", local_query)
        self.assertEqual([r["id"] for r in local["rows"]], [3, 2])
        self.assertEqual(local["rows"][0]["metadata"]["name"], "updated")
        self.assertEqual(local["routes"], [{"local": True, "scanned": 2, "total": 2, "candidates": 2}])
        self.evidence("crud", "新增 3 条记录。修改记录 3 后按 ID 读到向量 [0, 0, 0] 和元数据 updated。删除记录 4 后按 ID 读取返回 404。")
        self.begin_check("concurrent")
        self.observe("并发读取设置", request={"clients": 6, "requests": 18, "expected_order": [3, 2]})
        with ThreadPoolExecutor(max_workers=6) as pool:
            answers = list(pool.map(lambda _: self.search(), range(18)))
        self.assertTrue(all([r["id"] for r in a["rows"]] == [3, 2] for a in answers))
        with ThreadPoolExecutor(max_workers=4) as pool:
            same = list(
                pool.map(
                    lambda _: self.request(
                        "/api/records",
                        "POST",
                        {"id": 8, "vector": [9, 9, 9]},
                        key="same-concurrent-request",
                    ),
                    range(4),
                )
            )
        self.observe("并发写入的全部回执", actual={"receipts": same})
        self.assertEqual(len({r["revision"] for r in same}), 1)
        self.assertTrue(all(r["id"] == 8 for r in same))
        self.evidence("concurrent", "6 个并发客户端完成 18 次查询，排序一致。4 次并发重试同一写入，只提交了一个版本。")
        self.begin_check("failover")
        healthy = self.search(label="两个节点在线时的查询基线")
        self.assertEqual([r["id"] for r in healthy["rows"]], [3, 2, 8])
        self.assertFalse(any(route["replica"] for route in healthy["routes"]))
        for n in (1, 2):
            self.cluster_step("stop", f"node{n}")
            status = self.request("/api/status", label=f"确认节点 {n} 已离线")
            self.assertFalse(status["nodes"][n - 1]["online"])
            result = self.search(label=f"节点 {n} 离线时执行同一查询")
            self.assertEqual([r["id"] for r in result["rows"]], [3, 2, 8])
            self.assertEqual([(r["shard"], r["node"], r["replica"]) for r in result["routes"]],
                             [(shard, 3 - n, shard == n - 1) for shard in range(2)])
            self.request("/api/records", "POST", {"id": 99, "vector": [1, 1, 1]}, expected=503)
            self.cluster_step("start", f"node{n}")
            status = self.request("/api/status", label=f"确认节点 {n} 恢复可读")
            self.assertTrue(status["nodes"][n - 1]["ready"])
        for n in (1, 2):
            self.request(f"/api/nodes/{n}/stop", "POST", {})
        time.sleep(0.25)
        self.search(expected=503, label="两个节点都离线时执行分布式查询")
        logs = (self.cfg.folder / "coordinator.log").read_text(encoding="utf-8", errors="replace")
        self.observe("协调节点日志中的分片调用失败", actual={"lines": [
            line for line in logs.splitlines() if "search mode=" in line and "failed:" in line
        ]})
        local = self.request("/api/search", "POST", local_query)
        self.assertEqual([r["id"] for r in local["rows"]], [3, 2, 8])
        self.assertEqual(local["rows"][0]["vector"], [0, 0, 0])
        for n in (1, 2):
            self.request(f"/api/nodes/{n}/start", "POST", {})
        self.assertEqual(self.request("/api/status")["count"], 3)
        self.assertEqual(self.request("/api/records/2")["metadata"], rows[0]["metadata"])
        self.evidence("failover", "分别真实停止两个数据节点，另一节点的副本接管且排序不变。双节点离线时分布式查询返回 503。")

        self.begin_check("restart")
        identity = rpc(self.port, "/_identity", token=self.cfg.token)
        self.observe("重启前的协调节点进程", actual=identity)
        self.cluster_step("stop", "coordinator")
        # Deterministically reproduce a crash after only node 1 acknowledged a revision.
        with database(self.cfg.folder / "coordinator.db") as db:
            rev = db.execute("SELECT MAX(rev)+1 FROM journal").fetchone()[0]
            staged = [{"id": 3, "vector": [7, 7, 7], "metadata": {}}]
            db.execute("INSERT INTO journal VALUES (?,?,NULL,'',0)", (rev, encode(staged).decode()))
        ack = rpc(self.cfg.nodes[0], "/apply", {"rev": rev, "rows": staged}, token=self.cfg.token)
        self.observe("模拟写入中断，仅节点 1 收到待提交版本", request={"revision": rev, "rows": staged}, actual=ack)
        old = rpc(
            self.cfg.nodes[0], "/get", {"rev": rev - 1, "shard": shard_for(3, self.strategy), "id": 3},
            token=self.cfg.token,
        )
        self.assertEqual(old["rows"][0]["vector"], [0, 0, 0])
        self.observe("旧提交版本仍能读取", request={"revision": rev - 1, "id": 3}, actual=old)
        self.cluster_step("start", "coordinator")
        recovered = rpc(self.port, "/_identity", token=self.cfg.token)
        self.observe("重启后的协调节点进程", actual=recovered)
        self.assertNotEqual(identity["pid"], recovered["pid"])
        for _ in range(30):
            state = self.request("/api/status")
            if state["revision"] == rev:
                break
            time.sleep(0.15)
        self.assertEqual(state["revision"], rev)
        self.assertEqual(self.request("/api/records/3", label="按 ID 检查恢复的向量")["vector"], [7, 7, 7])
        self.assertEqual(self.request("/api/records/2", label="按 ID 检查原有记录的元数据")["metadata"], rows[0]["metadata"])
        self.evidence("restart", f"协调节点重启后补齐版本 {rev}，恢复记录 3 的向量 [7, 7, 7]，原有元数据可读。")

    def test_equal_l2_distances_sort_by_id(self):
        for ident, vector in [
            (20, [0.875, 0.21875, 0.4375]),
            (21, [0.625, 0.03125, 0.1875]),
        ]:
            self.request("/api/records", "POST", {"id": ident, "vector": vector})
            self.addCleanup(self.request, f"/api/records/{ident}", "DELETE", {})

        # 两个向量和查询的差值逐维互为相反数，平方距离应相同。
        for mode in ("exact", "single"):
            response = self.request("/api/search", "POST", {
                "vector": [0.75, 0.125, 0.3125], "k": 2, "mode": mode,
            })
            self.assertEqual([row["id"] for row in response["rows"]], [20, 21])
            self.assertEqual([row["distance"] for row in response["rows"]], [0.0400390625] * 2)


class HashClusterTest(ClusterTest):
    strategy = "hash"


if __name__ == "__main__":
    unittest.main(verbosity=2)
