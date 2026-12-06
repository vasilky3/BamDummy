import asyncio
import zipfile
from pathlib import Path

from bamdummy.config import PrinterSettings
from bamdummy.printer import EmulatedPrinter
from bamdummy.tasks import TaskStore


def _zip(path: Path) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", ";LAYER:1\nG1 X0\n;LAYER:2\n")


def test_task_survives_ftp_delete(tmp_path: Path):
    ftp = tmp_path / "ftp"
    ftp.mkdir()
    source = ftp / "Bench.3mf"
    _zip(source)
    store = TaskStore(tmp_path / "tasks")
    record = store.archive(
        source,
        {
            "filename": "Bench.3mf",
            "plate": "Metadata/plate_1.gcode",
            "use_ams": False,
            "ams_mapping": [-1],
            "subtask_name": "Bench",
            "state": "PREPARE",
        },
    )
    source.unlink()
    assert not source.exists()
    stored = store.file_path(record["id"])
    assert stored is not None and stored.is_file()
    assert stored.read_bytes()[:2] == b"PK"
    updated = store.update(record["id"], state="FINISH", percent=100)
    assert updated is not None
    assert updated["finished_at"]
    assert store.list_tasks()[0]["state"] == "FINISH"


def test_accepted_project_is_kept_after_the_ftp_name_is_removed(tmp_path: Path):
    settings = PrinterSettings(id="mini", serial="03000A000000001", simulate_seconds=30)
    printer = EmulatedPrinter(settings, tmp_path)
    printer.ftp_root.mkdir(parents=True)
    source = printer.ftp_root / "Bench.3mf"
    _zip(source)
    asyncio.run(
        printer._on_command(
            {
                "print": {
                    "command": "project_file",
                    "sequence_id": "42",
                    "file": "Bench.3mf",
                    "url": "ftp://Bench.3mf",
                    "param": "Metadata/plate_1.gcode",
                    "use_ams": False,
                    "subtask_name": "Bench",
                }
            }
        )
    )
    source.unlink()
    stored = printer.tasks.file_path(printer.state.task_id or "")
    assert stored is not None and stored.is_file()
    assert printer.state.total_layer_num == 2
    assert printer.state.gcode_state == "PREPARE"
