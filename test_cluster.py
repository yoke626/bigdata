"""用临时数据库和本机端口，启动独立进程做端到端测试。"""

import http.client
import json
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

from vectorlab.common import ROOT, Config, Problem, database, encode, rpc, shard_for


class ClusterTest(unittest.TestCase):
    strategy = "parity"

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        with ExitStack() as stack:
            sockets = [stack.enter_context(socket.socket()) for _ in range(3)]
            for sock in sockets:
                sock.bind(("127.0.0.1", 0))
            cls.port, *nodes = [s.getsockname()[1] for s in sockets]
        path = Path(cls.tmp.name) / "config.json"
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
        cls.addClassCleanup(subprocess.run, cls.manage + ["stop"], check=True, capture_output=True)
        subprocess.run(cls.manage + ["start"], check=True, capture_output=True)

    def request(self, path, method="GET", body=None, key=None, expected=200):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=12)
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Idempotency-Key"] = key
        try:
            conn.request(method, path, None if body is None else encode(body), headers)
            response = conn.getresponse()
            data = json.loads(response.read())
            self.assertEqual(response.status, expected, data)
            return data
        finally:
            conn.close()

    def search(self, k=5, expected=200):
        return self.request("/api/search", "POST", {"vector": [0, 0, 0], "k": k}, expected=expected)

    def test_rpc_times_out_if_peer_does_not_respond(self):
        with socket.socket() as idle_peer:
            idle_peer.bind(("127.0.0.1", 0))
            idle_peer.listen()
            started = time.monotonic()
            with self.assertRaises(Problem) as failure:
                rpc(idle_peer.getsockname()[1], "/health", timeout=0.25)
            elapsed = time.monotonic() - started
        self.assertEqual(failure.exception.status, 503)
        self.assertGreaterEqual(elapsed, 0.2)
        self.assertLess(elapsed, 3)

    def test_crud_failover_and_restart(self):
        self.assertEqual(self.search()["rows"], [])
        rows = [
            {"id": i, "vector": v, "metadata": {"name": f"记录{i}"}}
            for i, v in [(2, [1, 0, 0]), (3, [0, 2, 0]), (4, [-1, 0, 0])]
        ]
        for row in rows:
            res = self.request("/api/records", "POST", row, key=f"op-{row['id']}")
            retry = self.request("/api/records", "POST", row, key=f"op-{row['id']}")
            self.assertEqual(res, retry)
        self.request("/api/records", "POST", rows[1], key="op-2", expected=409)
        self.request("/api/records", "POST", rows[0], expected=409)
        self.assertEqual([r["id"] for r in self.search()["rows"]], [2, 4, 3])
        self.assertEqual(self.search(1)["rows"][0]["id"], 2)
        cosine = {"vector": [1, 0, 0], "k": 3, "metric": "cosine"}
        expected_cosine = [(2, 0.0), (3, 1.0), (4, 2.0)]
        for mode in ("exact", "single", "ivf"):
            ranked = self.request("/api/search", "POST", {**cosine, "mode": mode})
            self.assertEqual([(row["id"], row["distance"]) for row in ranked["rows"]], expected_cosine)
        self.request("/api/search", "POST", {**cosine, "vector": [0, 0, 0]}, expected=400)
        self.request("/api/search", "POST", {**cosine, "metric": "unknown"}, expected=400)
        self.search(0, 400)
        self.request("/api/search", "POST", {"vector": [1], "k": 1}, expected=400)
        self.request("/api/records", "POST", {"id": True, "vector": [0, 0, 0]}, expected=400)
        ivf_query = {"vector": [0, 0, 0], "k": 5, "mode": "ivf", "nprobe": 1}
        self.request("/api/search", "POST", {**ivf_query, "nprobe": 0}, expected=400)
        initial = self.request("/api/search", "POST", ivf_query)
        self.assertEqual([row["id"] for row in initial["rows"]], [2, 4, 3])
        self.request(
            "/api/records/3", "PUT", {"vector": [0, 0, 0], "metadata": {"name": "updated"}}
        )
        self.assertEqual(self.search(1)["rows"][0]["metadata"]["name"], "updated")
        updated = self.request("/api/search", "POST", ivf_query)
        self.assertEqual([row["id"] for row in updated["rows"]], [3, 2, 4])
        self.assertEqual(updated["rows"][0]["metadata"]["name"], "updated")
        self.request("/api/records/4", "DELETE", {})
        self.request("/api/records/4", expected=404)
        local_query = {"vector": [0, 0, 0], "k": 5, "mode": "single"}
        local = self.request("/api/search", "POST", local_query)
        self.assertEqual([r["id"] for r in local["rows"]], [3, 2])
        self.assertEqual(local["rows"][0]["metadata"]["name"], "updated")
        self.assertEqual(local["routes"], [{"local": True, "scanned": 2, "total": 2, "candidates": 2}])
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
        self.assertEqual(len({r["revision"] for r in same}), 1)
        for node in ("node1", "node2"):
            subprocess.run(self.manage + ["stop", node], check=True, capture_output=True)
            result = self.search()
            self.assertEqual([r["id"] for r in result["rows"]], [3, 2, 8])
            self.assertEqual(sum(r["replica"] for r in result["routes"]), 1)
            self.request("/api/records", "POST", {"id": 99, "vector": [1, 1, 1]}, expected=503)
            subprocess.run(self.manage + ["start", node], check=True, capture_output=True)
        subprocess.run(self.manage + ["stop", "coordinator"], check=True, capture_output=True)
        # Deterministically reproduce a crash after only node 1 acknowledged a revision.
        with database(self.cfg.folder / "coordinator.db") as db:
            rev = db.execute("SELECT MAX(rev)+1 FROM journal").fetchone()[0]
            staged = [{"id": 3, "vector": [7, 7, 7], "metadata": {}}]
            db.execute("INSERT INTO journal VALUES (?,?,NULL,'',0)", (rev, encode(staged).decode()))
        rpc(self.cfg.nodes[0], "/apply", {"rev": rev, "rows": staged}, token=self.cfg.token)
        old = rpc(
            self.cfg.nodes[0], "/get", {"rev": rev - 1, "shard": shard_for(3, self.strategy), "id": 3},
            token=self.cfg.token,
        )
        self.assertEqual(old["rows"][0]["vector"], [0, 0, 0])
        subprocess.run(self.manage + ["start", "coordinator"], check=True, capture_output=True)
        for _ in range(30):
            if self.request("/api/status")["revision"] == rev:
                break
            time.sleep(0.15)
        self.assertEqual(self.request("/api/records/3")["vector"], [7, 7, 7])
        for n in (1, 2):
            self.request(f"/api/nodes/{n}/stop", "POST", {})
        time.sleep(0.25)
        self.search(expected=503)
        local = self.request("/api/search", "POST", local_query)
        self.assertEqual([r["id"] for r in local["rows"]], [2, 3, 8])
        self.assertEqual(local["rows"][1]["vector"], [7, 7, 7])
        for n in (1, 2):
            self.request(f"/api/nodes/{n}/start", "POST", {})
        self.assertEqual(self.request("/api/status")["count"], 3)
        self.assertEqual(self.request("/api/records/2")["metadata"], rows[0]["metadata"])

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
