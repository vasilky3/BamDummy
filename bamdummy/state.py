"""A1 mini print state, with no AMS unit.

Bambuddy publishes commands to ``device/<serial>/request`` and reads
``device/<serial>/report``. This module turns those JSON commands into the
status object an A1 mini with an empty AMS list reports.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import urlparse

from bamdummy.config import PrinterSettings

BUSY_STATES = frozenset({"PREPARE", "SLICING", "RUNNING", "PAUSE"})
STARTABLE_STATES = frozenset({"IDLE", "FINISH", "FAILED"})
BUSY_PRINT_ERROR = 0x05004004
AMBIENT_C = 25.0
HEAT_RATE_C_PER_S = 8.0


def project_filename(block: dict) -> str:
    for key in ("file", "url"):
        raw = str(block.get(key) or "").strip()
        if not raw:
            continue
        if "://" in raw:
            raw = urlparse(raw).path
        name = raw.replace("\\", "/").rstrip("/").split("/")[-1]
        if name:
            return name
    return ""


def _wire_color(color: str) -> str:
    text = (color or "").strip().lstrip("#").upper()
    if len(text) == 6:
        text += "FF"
    return text or "00000000"


@dataclass
class Outcome:
    reports: list[dict] = field(default_factory=list)
    project: dict | None = None
    spool_dirty: bool = False


class PrinterState:
    def __init__(self, config: PrinterSettings, clock: Callable[[], float] | None = None):
        self.config = config
        self._clock = clock or time.monotonic
        self.gcode_state = "IDLE"
        self.gcode_file = ""
        self.subtask_name = ""
        self.mc_percent = 0
        self.mc_remaining_time = 0
        self.layer_num = 0
        self.total_layer_num = 0
        self.bed_temper = AMBIENT_C
        self.bed_target = 0.0
        self.nozzle_temper = AMBIENT_C
        self.nozzle_target = 0.0
        self.fan_part = 0
        self.fan_aux = 0
        self.fan_chamber = 0
        self.fan_heatbreak = 0
        self.spd_lvl = 2
        self.light_on = False
        self.print_error = 0
        self.hms: list[dict] = []
        self.tray_now = "255"
        self.stg_cur = -1
        self.task_id: str | None = None
        self.skipped_objects: list[int] = []
        self._sequence = 0
        self._job_started: float | None = None
        self._paused_total = 0.0
        self._paused_at: float | None = None
        self._last_tick: float | None = None
        self._task_snapshot: tuple | None = None

    def now(self) -> float:
        return self._clock()

    def prepare_window(self) -> float:
        return min(5.0, max(0.5, self.config.simulate_seconds * 0.1))

    def _elapsed(self, now: float) -> float:
        if self._job_started is None:
            return 0.0
        if self._paused_at is not None:
            return max(0.0, self._paused_at - self._job_started - self._paused_total)
        return max(0.0, now - self._job_started - self._paused_total)

    def tick(self) -> bool:
        """Advance simulation. Return True when the on-disk task record should be rewritten."""
        now = self.now()
        if self._last_tick is None:
            self._last_tick = now
            return False
        dt = max(0.0, now - self._last_tick)
        self._last_tick = now
        self.bed_temper = _approach(self.bed_temper, self.bed_target, dt)
        self.nozzle_temper = _approach(self.nozzle_temper, self.nozzle_target, dt)

        if self.gcode_state == "PREPARE":
            elapsed = self._elapsed(now)
            window = self.prepare_window()
            self.stg_cur = 13 if elapsed < window / 2 else 1
            self.mc_percent = 0
            self.mc_remaining_time = max(1, int(self.config.simulate_seconds / 60) or 1)
            if elapsed >= window:
                self.gcode_state = "RUNNING"
                self.stg_cur = 0
        elif self.gcode_state == "RUNNING":
            elapsed = self._elapsed(now) - self.prepare_window()
            duration = max(1.0, float(self.config.simulate_seconds))
            fraction = min(1.0, max(0.0, elapsed / duration))
            self.mc_percent = int(fraction * 100)
            self.layer_num = int(fraction * self.total_layer_num) if self.total_layer_num else 0
            remaining_s = max(0.0, duration - elapsed)
            self.mc_remaining_time = int(remaining_s // 60)
            self.stg_cur = 0
            if fraction >= 1.0:
                self.gcode_state = "FINISH"
                self.mc_percent = 100
                self.mc_remaining_time = 0
                self.layer_num = self.total_layer_num
                self.stg_cur = -1
                self._job_started = None
        snapshot = (self.gcode_state, self.mc_percent, self.task_id)
        changed = snapshot != self._task_snapshot
        self._task_snapshot = snapshot
        return changed and self.task_id is not None

    def status_payload(self) -> dict:
        self._sequence += 1
        spool = self.config.spool
        return {
            "print": {
                "command": "push_status",
                "sequence_id": str(self._sequence),
                "msg": 0,
                "gcode_state": self.gcode_state,
                "gcode_file": self.gcode_file,
                "subtask_name": self.subtask_name,
                "mc_percent": self.mc_percent,
                "mc_remaining_time": self.mc_remaining_time,
                "layer_num": self.layer_num,
                "total_layer_num": self.total_layer_num,
                "bed_temper": round(self.bed_temper, 1),
                "bed_target_temper": round(self.bed_target, 1),
                "nozzle_temper": round(self.nozzle_temper, 1),
                "nozzle_target_temper": round(self.nozzle_target, 1),
                "chamber_temper": AMBIENT_C,
                "wifi_signal": self.config.wifi_signal,
                "spd_lvl": self.spd_lvl,
                "spd_mag": 100,
                "stg_cur": self.stg_cur,
                "stg": [self.stg_cur] if self.stg_cur >= 0 else [],
                "print_error": self.print_error,
                "hms": list(self.hms),
                "home_flag": 0,
                "sdcard": False,
                "ams_status": 0,
                "lights_report": [
                    {"node": "chamber_light", "mode": "on" if self.light_on else "off"}
                ],
                "cooling_fan_speed": str(self.fan_part),
                "big_fan1_speed": str(self.fan_aux),
                "big_fan2_speed": str(self.fan_chamber),
                "heatbreak_fan_speed": str(self.fan_heatbreak),
                "nozzle_diameter": self.config.nozzle_diameter,
                "nozzle_type": self.config.nozzle_type,
                "ipcam": {
                    "ipcam_dev": "1",
                    "ipcam_record": "enable",
                    "timelapse": "disable",
                    "resolution": "1080p",
                },
                "ams": {
                    "ams": [],
                    "ams_exist_bits": "0",
                    "tray_exist_bits": "0",
                    "tray_now": self.tray_now,
                    "version": 0,
                },
                "vt_tray": {
                    "id": "254",
                    "tray_id_name": "",
                    "tray_info_idx": spool.tray_info_idx,
                    "tray_type": spool.type,
                    "tray_sub_brands": "",
                    "tray_color": _wire_color(spool.color),
                    "nozzle_temp_min": str(spool.nozzle_temp_min),
                    "nozzle_temp_max": str(spool.nozzle_temp_max),
                    "remain": 100,
                    "k": 0.0,
                    "tag_uid": "0000000000000000",
                },
            }
        }

    def version_payload(self, sequence_id: str) -> dict:
        serial = self.config.serial
        product = self.config.product_name or "A1 mini"
        modules = []
        for name, sw, hw in (
            ("ota", "01.07.00.00", "OTA"),
            ("esp32", "01.07.22.25", "AP05"),
            ("mc", "00.00.10.00", "MC07"),
        ):
            modules.append(
                {
                    "name": name,
                    "product_name": product,
                    "sw_ver": sw,
                    "sw_new_ver": "",
                    "hw_ver": hw,
                    "sn": serial,
                    "flag": 0,
                }
            )
        return {"info": {"command": "get_version", "sequence_id": str(sequence_id), "module": modules}}

    def public_dict(self) -> dict:
        return {
            "gcode_state": self.gcode_state,
            "gcode_file": self.gcode_file,
            "subtask_name": self.subtask_name,
            "mc_percent": self.mc_percent,
            "mc_remaining_time": self.mc_remaining_time,
            "layer_num": self.layer_num,
            "total_layer_num": self.total_layer_num,
            "bed_temper": round(self.bed_temper, 1),
            "bed_target_temper": round(self.bed_target, 1),
            "nozzle_temper": round(self.nozzle_temper, 1),
            "nozzle_target_temper": round(self.nozzle_target, 1),
            "chamber_temper": AMBIENT_C,
            "spd_lvl": self.spd_lvl,
            "light_on": self.light_on,
            "print_error": self.print_error,
            "hms": list(self.hms),
            "tray_now": self.tray_now,
            "stg_cur": self.stg_cur,
            "task_id": self.task_id,
            "wifi_signal": self.config.wifi_signal,
            "nozzle_diameter": self.config.nozzle_diameter,
            "nozzle_type": self.config.nozzle_type,
            "spool": self.config.spool.to_dict(),
            "fans": {
                "part": self.fan_part,
                "aux": self.fan_aux,
                "chamber": self.fan_chamber,
                "heatbreak": self.fan_heatbreak,
            },
        }

    def handle(self, message: dict, file_exists: Callable[[str], bool]) -> Outcome:
        if not isinstance(message, dict):
            return Outcome()
        if "pushing" in message and isinstance(message["pushing"], dict):
            return Outcome([self.status_payload()])
        if "info" in message and isinstance(message["info"], dict):
            info = message["info"]
            if info.get("command") == "get_version":
                return Outcome([self.version_payload(str(info.get("sequence_id", "0")))])
        if "system" in message and isinstance(message["system"], dict):
            return Outcome([self._system(message["system"])])
        if "print" in message and isinstance(message["print"], dict):
            return self._print(message["print"], file_exists)
        return Outcome()

    def _ack(self, command: str, sequence_id: object, **extra) -> dict:
        body = {"command": command, "sequence_id": str(sequence_id), "result": "success"}
        body.update(extra)
        return {"print": body}

    def _system(self, block: dict) -> dict:
        command = str(block.get("command") or "")
        sequence_id = str(block.get("sequence_id", "0"))
        if command == "ledctrl":
            mode = str(block.get("led_mode") or "").lower()
            self.light_on = mode == "on"
        return {
            "system": {
                "command": command,
                "sequence_id": sequence_id,
                "result": "success",
                "led_mode": "on" if self.light_on else "off",
            }
        }

    def _print(self, block: dict, file_exists: Callable[[str], bool]) -> Outcome:
        command = str(block.get("command") or "")
        sequence_id = block.get("sequence_id", "0")
        if command in ("project_file", "gcode_file"):
            return self._start_project(block, file_exists)
        if command == "pause":
            self.pause()
            return Outcome([self._ack(command, sequence_id)])
        if command == "resume":
            self.resume()
            return Outcome([self._ack(command, sequence_id)])
        if command == "stop":
            self.stop()
            return Outcome([self._ack(command, sequence_id)])
        if command == "print_speed":
            try:
                level = int(block.get("param") or 2)
            except (TypeError, ValueError):
                level = 2
            self.spd_lvl = min(4, max(1, level))
            return Outcome([self._ack(command, sequence_id, param=str(self.spd_lvl))])
        if command == "gcode_line":
            self._gcode(str(block.get("param") or ""))
            return Outcome([self._ack(command, sequence_id)])
        if command == "clean_print_error":
            self.print_error = 0
            self.hms = []
            return Outcome([self._ack(command, sequence_id)])
        if command == "skip_objects":
            objects = block.get("obj_list") or []
            self.skipped_objects = [int(item) for item in objects if _is_int(item)]
            return Outcome([self._ack(command, sequence_id)])
        if command == "ams_filament_setting":
            self._apply_spool(block)
            return Outcome([self._ack(command, sequence_id)], spool_dirty=True)
        if command == "ams_change_filament":
            self._external_load(block)
            return Outcome([self._ack(command, sequence_id, tray_now=self.tray_now)])
        if command in ("ams_control", "ams_get_rfid", "extrusion_cali_get", "extrusion_cali_set", "extrusion_cali_del", "extrusion_cali_sel"):
            return Outcome([self._ack(command, sequence_id)])
        if command:
            return Outcome([self._ack(command, sequence_id)])
        return Outcome()

    def _start_project(self, block: dict, file_exists: Callable[[str], bool]) -> Outcome:
        command = str(block.get("command") or "project_file")
        sequence_id = block.get("sequence_id", "0")
        filename = project_filename(block)
        if not filename or not file_exists(filename):
            return Outcome(
                [
                    self._ack(
                        command,
                        sequence_id,
                        result="failed",
                        reason="file not found",
                        file=filename,
                    )
                ]
            )
        if self.gcode_state in BUSY_STATES:
            return Outcome(
                [
                    self._ack(
                        command,
                        sequence_id,
                        result="failed",
                        reason="busy",
                        print_error=BUSY_PRINT_ERROR,
                        file=filename,
                    )
                ]
            )
        subtask = str(block.get("subtask_name") or filename.removesuffix(".3mf"))
        self.gcode_state = "PREPARE"
        self.gcode_file = filename
        self.subtask_name = subtask
        self.mc_percent = 0
        self.layer_num = 0
        self.mc_remaining_time = max(1, int(self.config.simulate_seconds / 60) or 1)
        self.stg_cur = 13
        self.print_error = 0
        self._job_started = self.now()
        self._paused_total = 0.0
        self._paused_at = None
        self._task_snapshot = None
        project = {
            "filename": filename,
            "plate": str(block.get("param") or "Metadata/plate_1.gcode"),
            "timelapse": bool(block.get("timelapse")),
            "bed_leveling": bool(block.get("bed_leveling")),
            "auto_bed_leveling": block.get("auto_bed_leveling"),
            "flow_cali": bool(block.get("flow_cali")),
            "vibration_cali": bool(block.get("vibration_cali")),
            "use_ams": bool(block.get("use_ams")),
            "ams_mapping": block.get("ams_mapping"),
            "ams_mapping2": block.get("ams_mapping2"),
            "subtask_name": subtask,
            "sequence_id": str(sequence_id),
        }
        ack = self._ack(
            command,
            sequence_id,
            param=project["plate"],
            subtask_name=subtask,
            gcode_state="PREPARE",
            gcode_file=filename,
            gcode_file_prepare_percent="0",
        )
        return Outcome([ack], project=project)

    def begin_layers(self, total: int) -> None:
        self.total_layer_num = max(0, int(total))

    def pause(self) -> None:
        if self.gcode_state in ("PREPARE", "RUNNING") and self._paused_at is None:
            self._paused_at = self.now()
            self.gcode_state = "PAUSE"

    def resume(self) -> None:
        if self.gcode_state == "PAUSE" and self._paused_at is not None:
            self._paused_total += self.now() - self._paused_at
            self._paused_at = None
            elapsed = self._elapsed(self.now())
            self.gcode_state = "PREPARE" if elapsed < self.prepare_window() else "RUNNING"

    def stop(self) -> None:
        self.gcode_state = "IDLE"
        self.gcode_file = ""
        self.subtask_name = ""
        self.mc_percent = 0
        self.layer_num = 0
        self.total_layer_num = 0
        self.mc_remaining_time = 0
        self.stg_cur = -1
        self._job_started = None
        self._paused_at = None

    def fail(self, print_error: int = 0) -> None:
        self.gcode_state = "FAILED"
        self.mc_remaining_time = 0
        self.stg_cur = -1
        self._job_started = None
        self._paused_at = None
        if print_error:
            self.print_error = int(print_error)

    def set_percent(self, percent: int) -> None:
        percent = max(0, min(100, int(percent)))
        self.mc_percent = percent
        if self.gcode_state not in ("RUNNING", "PAUSE", "PREPARE"):
            return
        target = self.prepare_window() + self.config.simulate_seconds * (percent / 100.0)
        if self._paused_at is not None:
            self._paused_at = self._job_started + self._paused_total + target if self._job_started else self.now()
            return
        self._job_started = self.now() - target - self._paused_total

    def set_light(self, on: bool) -> None:
        self.light_on = bool(on)

    def set_targets(self, nozzle: float | None = None, bed: float | None = None) -> None:
        if nozzle is not None:
            self.nozzle_target = float(nozzle)
        if bed is not None:
            self.bed_target = float(bed)

    def task_fields(self) -> dict:
        return {
            "state": self.gcode_state,
            "percent": self.mc_percent,
            "layer_num": self.layer_num,
            "total_layer_num": self.total_layer_num,
            "remaining_minutes": self.mc_remaining_time,
        }

    def _gcode(self, line: str) -> None:
        parts = line.replace("\n", " ").split()
        if not parts:
            return
        code = parts[0].upper()
        if code == "M104":
            temp = _word(parts, "S")
            if temp is not None:
                self.nozzle_target = temp
        elif code == "M140":
            temp = _word(parts, "S")
            if temp is not None:
                self.bed_target = temp
        elif code == "M106":
            speed = _word(parts, "S")
            fan = _word(parts, "P")
            value = 0 if speed is None else int(max(0, min(255, speed)))
            index = 1 if fan is None else int(fan)
            if index == 2:
                self.fan_aux = value
            elif index == 3:
                self.fan_chamber = value
            elif index == 10:
                self.fan_heatbreak = value
            else:
                self.fan_part = value

    def _apply_spool(self, block: dict) -> None:
        spool = self.config.spool
        if block.get("tray_type") is not None:
            spool.type = str(block.get("tray_type") or "")
        if block.get("tray_color") is not None:
            spool.color = _wire_color(str(block.get("tray_color") or ""))
        if block.get("tray_info_idx") is not None:
            spool.tray_info_idx = str(block.get("tray_info_idx") or "")
        for field_name, attr in (
            ("nozzle_temp_min", "nozzle_temp_min"),
            ("nozzle_temp_max", "nozzle_temp_max"),
        ):
            if block.get(field_name) is not None:
                try:
                    setattr(spool, attr, int(block[field_name]))
                except (TypeError, ValueError):
                    pass
        if spool.nozzle_temp_max:
            spool.nozzle_temp = spool.nozzle_temp_max

    def _external_load(self, block: dict) -> None:
        markers = [block.get("target"), block.get("slot_id"), block.get("curr_temp")]
        text = " ".join(str(item) for item in markers if item is not None)
        if "255" in {str(block.get("target")), str(block.get("slot_id"))}:
            self.tray_now = "255"
        elif text:
            self.tray_now = "254"


def _approach(current: float, target: float, dt: float) -> float:
    goal = target if target > 0 else AMBIENT_C
    step = HEAT_RATE_C_PER_S * dt
    if abs(goal - current) <= step:
        return goal
    return current + step if goal > current else current - step


def _word(parts: list[str], letter: str) -> float | None:
    prefix = letter.upper()
    for part in parts[1:]:
        if part.upper().startswith(prefix):
            try:
                return float(part[len(prefix) :])
            except ValueError:
                return None
    return None


def _is_int(value: object) -> bool:
    try:
        int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return True
