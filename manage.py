"""Start, inspect or stop a local three-process Vector Atlas cluster."""

import argparse
import sys
import time

from vectorlab.common import DEFAULT_CONFIG, Config, Handler, Problem, Server, rpc


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("command", choices=["start", "stop", "status", "serve"])
    parser.add_argument("role", choices=["node1", "node2", "coordinator"], nargs="?")
    args = parser.parse_args()
    cfg = Config(args.config)
    roles = {"node1": cfg.nodes[0], "node2": cfg.nodes[1], "coordinator": cfg.port}
    if (cfg.news and args.command in ("start", "serve") and
            not (cfg.folder / "news.jsonl").exists() and not (cfg.folder / "coordinator.db").exists()):
        sys.exit("Prepare the corpus first: python prepare_news.py --config " + str(cfg.path))

    if args.command == "serve":
        if not args.role:
            parser.error("serve requires a role")
        with Server(("127.0.0.1", roles[args.role]), Handler) as server:
            server.cfg, server.role = cfg, args.role
            server.internal = args.role != "coordinator"
            if server.internal:
                from vectorlab.storage import DataNode

                server.app = DataNode(cfg, int(args.role[-1]) - 1)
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
        return

    items = list(roles.items()) if not args.role else [(args.role, roles[args.role])]
    if args.command == "stop":
        items.reverse()
    for role, port in items:

        def identity():
            try:
                return rpc(port, "/_identity", token=cfg.token, timeout=0.5).get("role")
            except Problem:
                return None

        running = identity() == role
        if args.command == "status":
            print(f"{role:<12} {port}  {'online' if running else 'offline'}")
        elif args.command == "start" and not running:
            proc = cfg.launch(role)
            for _ in range(60):
                time.sleep(0.1)
                if identity() == role:
                    break
                if proc.poll() is not None:
                    break
            if identity() != role:
                sys.exit(f"Failed to start {role}. See {cfg.folder / (role + '.log')}")
            print(f"Started {role} on {port}")
        elif args.command == "stop" and running:
            rpc(port, "/_stop", {}, token=cfg.token)
            for _ in range(60):
                time.sleep(0.1)
                if identity() != role:
                    break
            print(f"Stopped {role}")
    if args.command == "start" and (not args.role or args.role == "coordinator"):
        print(f"Vector Atlas: http://127.0.0.1:{cfg.port}/")


if __name__ == "__main__":
    main()
