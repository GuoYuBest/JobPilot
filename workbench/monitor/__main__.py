"""仅监听回环地址，静态页面与监测 API 使用同一端口。"""

import argparse

import uvicorn

from workbench.monitor.backend.monitor_api import create_app

from . import DEFAULT_PORT


def main() -> None:
    parser = argparse.ArgumentParser(description="启动 JobPilot Agent 监测", allow_abbrev=False)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="本地端口，默认 %(default)s")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("端口需要在 1 到 65535 之间")

    # 浏览器保持 SSE 连接时，先结束事件流，避免服务一直等待连接关闭。
    def should_stop() -> bool:
        return server.should_exit

    config = uvicorn.Config(
        create_app(should_stop=should_stop),
        host="127.0.0.1",
        port=args.port,
        access_log=False,
        proxy_headers=False,
    )
    server = uvicorn.Server(config)
    server.run()
    if not server.started:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
