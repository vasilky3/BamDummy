"""Permanent on-disk copies of every 3MF print task.

The FTP root is the printer's live storage and honors DELE. Bambuddy deletes
the FTP name before uploading the same file again, so each accepted
``project_file`` is copied here and left in place.
"""

from __future__ import annotations

import json
import re
import shutil
import zipfile
from datetime import datetime, timezone
from pathlib import Path

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def estimate_layers(path: Path, plate: str) -> int:
    """Count layer markers in the plate gcode inside a 3MF. Fall back to 100."""
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            wanted = (plate or "").lstrip("/")
            member = wanted if wanted in names else ""
            if not member:
                gcodes = [name for name in names if name.lower().endswith(".gcode")]
                member = gcodes[0] if gcodes else ""
            if not member:
                return 100
            text = archive.read(member).decode("utf-8", "ignore")
    except (OSError, zipfile.BadZipFile, KeyError):
        return 100
    markers = re.findall(r"(?im)^; *layer[:_ ]", text)
    return len(markers) or 100


def _safe_name(filename: str) -> str:
    stem = Path(filename).stem
    cleaned = _SAFE.sub("_", stem).strip("._") or "task"
    return cleaned[:40]


class TaskStore:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def archive(self, source: Path, meta: dict) -> dict:
        task_id = f"{_stamp()}_{_safe_name(meta.get('filename') or source.name)}"
        folder = self.root / task_id
        folder.mkdir(parents=True, exist_ok=False)
        dest = folder / "file.3mf"
        shutil.copy2(source, dest)
        record = {
            "id": task_id,
            "filename": meta.get("filename") or source.name,
            "stored_as": "file.3mf",
            "bytes": dest.stat().st_size,
            "plate": meta.get("plate") or "",
            "timelapse": bool(meta.get("timelapse")),
            "bed_leveling": bool(meta.get("bed_leveling")),
            "auto_bed_leveling": meta.get("auto_bed_leveling"),
            "flow_cali": bool(meta.get("flow_cali")),
            "vibration_cali": bool(meta.get("vibration_cali")),
            "use_ams": bool(meta.get("use_ams")),
            "ams_mapping": meta.get("ams_mapping"),
            "ams_mapping2": meta.get("ams_mapping2"),
            "subtask_name": meta.get("subtask_name") or "",
            "state": meta.get("state") or "PREPARE",
            "percent": 0,
            "layer_num": 0,
            "total_layer_num": meta.get("total_layer_num") or 0,
            "remaining_minutes": 0,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "finished_at": None,
        }
        self._write(folder, record)
        return record

    def update(self, task_id: str, **fields) -> dict | None:
        folder = self._folder(task_id)
        if folder is None:
            return None
        record = self._read(folder)
        record.update(fields)
        if fields.get("state") in {"FINISH", "FAILED", "IDLE"} and not record.get("finished_at"):
            record["finished_at"] = datetime.now(timezone.utc).isoformat()
        self._write(folder, record)
        return record

    def list_tasks(self) -> list[dict]:
        records = []
        if not self.root.exists():
            return records
        for folder in self.root.iterdir():
            if not folder.is_dir():
                continue
            path = folder / "task.json"
            if not path.exists():
                continue
            try:
                records.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                continue
        records.sort(key=lambda item: item.get("started_at") or "", reverse=True)
        return records

    def file_path(self, task_id: str) -> Path | None:
        folder = self._folder(task_id)
        if folder is None:
            return None
        path = folder / "file.3mf"
        return path if path.is_file() else None

    def delete(self, task_id: str) -> bool:
        folder = self._folder(task_id)
        if folder is None:
            return False
        shutil.rmtree(folder)
        return True

    def _folder(self, task_id: str) -> Path | None:
        if not task_id or Path(task_id).name != task_id or ".." in task_id:
            return None
        folder = self.root / task_id
        if not folder.is_dir():
            return None
        return folder

    @staticmethod
    def _read(folder: Path) -> dict:
        return json.loads((folder / "task.json").read_text(encoding="utf-8"))

    @staticmethod
    def _write(folder: Path, record: dict) -> None:
        (folder / "task.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
