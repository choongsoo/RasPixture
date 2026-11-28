"""Entrypoint for running NixFrame."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from aiohttp import web

from nixframe.server import NixFrameApp


def main() -> None:
    parser = argparse.ArgumentParser(description="NixFrame Raspberry Pi Photo Frame Client")
    parser.add_argument("--host", default=None, help="Bind host (default from config.json, 0.0.0.0)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (default from config.json, 8420)")
    parser.add_argument("--log-level", default="INFO", help="Logging level (INFO, DEBUG, WARNING)")
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    base_dir = Path(__file__).resolve().parent
    nf = NixFrameApp(base_dir)
    cfg = nf.config_store.get()

    host = args.host or cfg["server"]["host"]
    port = args.port or int(cfg["server"]["port"])

    logging.getLogger("nixframe").info(
        "Starting NixFrame on http://%s:%s (mDNS: http://%s.local:%s)",
        host,
        port,
        cfg["server"]["hostname"],
        port,
    )
    web.run_app(nf.build_web_app(), host=host, port=port, print=None)


if __name__ == "__main__":
    main()
