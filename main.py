"""Web 入口：启动本地 Web 交互界面。"""
import argparse

from litagent.web.server import serve as serve_web


def main():
    parser = argparse.ArgumentParser(description="LitAgent Web")
    parser.add_argument(
        "--web",
        action="store_true",
        help="启动本地 Web 交互界面（默认行为，保留参数兼容旧启动命令）",
    )
    parser.add_argument("--port", type=int, default=8000, help="Web 界面端口，默认 8000")
    parser.add_argument(
        "--host",
        default=None,
        help="Web 监听地址；默认读取 LITAGENT_HOST，未设置则 127.0.0.1",
    )
    args = parser.parse_args()
    serve_web(host=args.host, port=args.port)


if __name__ == "__main__":
    main()
