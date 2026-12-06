"""Run BamDummy: ``python -m bamdummy``."""

from __future__ import annotations

import logging
from pathlib import Path

import uvicorn

from bamdummy.app import Application
from bamdummy.config import load_config


def config_path() -> Path:
    cwd = Path.cwd() / "config.yaml"
    if cwd.exists():
        return cwd
    return Path(__file__).resolve().parent.parent / "config.yaml"


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    path = config_path()
    loaded = load_config(path)
    application = Application(path)
    uvicorn.run(application.fastapi, host=loaded.web.host, port=loaded.web.port, log_level="info")


if __name__ == "__main__":
    main()
