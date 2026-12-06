"""Web UI paths. Routes live on Application so they can see the printer list."""

from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent / "static"
