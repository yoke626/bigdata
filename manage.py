"""命令行入口。用 start、status、stop 管理三个本机服务。"""

import argparse
import sys
import time

from vectorlab.common import DEFAULT_CONFIG, Config, Handler, Problem, Server, constrain_process, rpc


def serve(cfg, role, port):
    """子进程从这里开始运行。协调节点和数据节点使用同一个 HTTP 外壳。"""
    cfg.resources = constrain_process(cfg)
    with Server(("127.0.0.1", port), Handler) as server:
        server.cfg, server.role = cfg, role
        server.internal = role != "coordinator"
        # 延后导入，让 CPU 和线程设置先于 NumPy、ONNX 等计算库生效。
        if server.internal:
            from vectorlab.storage import DataNode

            server.app = DataNode(cfg, int(role[-1]) - 1)
        else:
            from vectorlab.coordinator import Coordinator

            server.app = Coordinator(cfg)
        try:
            server.serve_forever(poll_interval=0.1)
        except KeyboardInterrupt:
            pass
        finally:
            if not server.internal:
                server.app.close()


def is_running(cfg, role, port):
    """确认端口上运行的是本集群的指定角色。"""
    try:
        identity = rpc(port, "/_identity", token=cfg.token, timeout=0.5)
        return identity.get("role") == role
    except Problem:
        return False


def start_role(cfg, role, port):
    """启动子进程并等待它能接收请求。论文语料预热会在后台继续。"""
    child = cfg.launch(role)
    log = cfg.folder / f"{role}.log"
    for _ in range(max(120, int(cfg.timeout * 20))):
        time.sleep(0.1)
        if is_running(cfg, role, port):
            print(f"Started {role} on {port}")
            return
        if child.poll() is not None:
            sys.exit(f"{role} 提前退出，请查看 {log}")
    sys.exit(f"{role} 启动超时，请查看 {log}")


def stop_role(cfg, role, port):
    """通知子进程自己退出，然后确认它已经停止。"""
    try:
        rpc(port, "/_stop", {}, token=cfg.token)
    except Problem as exc:
        # 进程可能已退出，来不及返回 HTTP 响应。下面用角色探测确认。
        if exc.status != 503:
            sys.exit(str(exc))
    for _ in range(60):
        time.sleep(0.1)
        if not is_running(cfg, role, port):
            print(f"Stopped {role}")
            return
    sys.exit(f"{role} 停止超时，请查看 {cfg.folder / f'{role}.log'}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("command", choices=["start", "stop", "status", "serve"])
    parser.add_argument("role", choices=["node1", "node2", "coordinator"], nargs="?")
    args = parser.parse_args()
    cfg = Config(args.config)
    roles = {"node1": cfg.nodes[0], "node2": cfg.nodes[1], "coordinator": cfg.port}
    if (cfg.news and args.command in ("start", "serve") and
            not (cfg.folder / "news.jsonl").exists() and not (cfg.folder / "coordinator.db").exists()):
        sys.exit("Prepare the corpus first: python -m scripts.prepare_news --config " + str(cfg.path))
    if cfg.papers and args.command == "start":
        for folder in (cfg.paper_data, *cfg.paper_supplements):
            if not all((folder / name).is_file() for name in ("papers.jsonl", "vectors.npy", "encoding.json")):
                sys.exit(f"论文向量文件未就绪，请先运行 python -m scripts.prepare_papers --dir \"{folder}\"")

    if args.command == "serve":
        if not args.role:
            parser.error("serve requires a role")
        serve(cfg, args.role, roles[args.role])
        return

    # 启动时先开数据节点。停止时先关协调节点，停止接收新查询和写入。
    items = list(roles.items()) if not args.role else [(args.role, roles[args.role])]
    if args.command == "stop":
        items.reverse()
    for role, port in items:
        running = is_running(cfg, role, port)
        if args.command == "status":
            print(f"{role:<12} {port}  {'online' if running else 'offline'}")
        elif args.command == "start" and not running:
            start_role(cfg, role, port)
        elif args.command == "stop" and running:
            stop_role(cfg, role, port)
    if args.command == "start" and (not args.role or args.role == "coordinator"):
        print(f"Vector Atlas: http://127.0.0.1:{cfg.port}/")


if __name__ == "__main__":
    main()
