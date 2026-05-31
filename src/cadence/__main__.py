"""Entry point: `cadence` / `python -m cadence` — runs the helper under uvicorn."""

from __future__ import annotations

import uvicorn

from .app import create_app
from .config import load_config


def main() -> None:
    cfg = load_config()
    app = create_app(cfg)
    uvicorn.run(app, host=cfg.server.host, port=cfg.server.port)


if __name__ == "__main__":
    main()
