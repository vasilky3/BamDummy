from bamdummy.config import PrinterSettings
from bamdummy.state import BUSY_PRINT_ERROR, PrinterState


def _state(seconds: int = 10) -> tuple[PrinterState, dict]:
    clock = {"now": 0.0}
    state = PrinterState(
        PrinterSettings(id="mini", simulate_seconds=seconds, serial="03000A000000001"),
        clock=lambda: clock["now"],
    )
    return state, clock


def _arm(state: PrinterState, clock: dict, at: float) -> None:
    clock["now"] = at
    state.tick()


def test_status_has_no_ams_unit():
    state, _clock = _state()
    status = state.status_payload()["print"]
    assert status["ams"]["ams"] == []
    assert status["ams"]["tray_now"] == "255"
    assert status["vt_tray"]["id"] == "254"
    assert status["sdcard"] is False
    modules = state.version_payload("7")["info"]["module"]
    assert [item["name"] for item in modules] == ["ota", "esp32", "mc"]
    assert all(not item["name"].startswith("ams") for item in modules)


def test_project_file_ack_echoes_sequence_and_runs():
    state, clock = _state()
    outcome = state.handle(
        {
            "print": {
                "command": "project_file",
                "sequence_id": "42",
                "file": "Bench.3mf",
                "url": "ftp://Bench.3mf",
                "param": "Metadata/plate_1.gcode",
                "use_ams": False,
                "ams_mapping": [-1],
                "subtask_name": "Bench",
            }
        },
        lambda _name: True,
    )
    ack = outcome.reports[0]["print"]
    assert ack["result"] == "success"
    assert ack["sequence_id"] == "42"
    assert ack["gcode_state"] == "PREPARE"
    assert outcome.project["filename"] == "Bench.3mf"
    assert state.gcode_state == "PREPARE"

    _arm(state, clock, 0.0)
    clock["now"] = 1.0
    state.tick()
    assert state.gcode_state == "RUNNING"

    clock["now"] = 12.0
    state.tick()
    assert state.gcode_state == "FINISH"
    assert state.mc_percent == 100


def test_second_project_while_busy_does_not_cancel():
    state, _clock = _state()
    state.handle({"print": {"command": "project_file", "file": "A.3mf", "sequence_id": "1"}}, lambda _n: True)
    outcome = state.handle(
        {"print": {"command": "project_file", "file": "B.3mf", "sequence_id": "2"}},
        lambda _n: True,
    )
    ack = outcome.reports[0]["print"]
    assert ack["result"] == "failed"
    assert ack["sequence_id"] == "2"
    assert ack["print_error"] == BUSY_PRINT_ERROR
    assert state.gcode_state == "PREPARE"
    assert state.gcode_file == "A.3mf"
    assert state.print_error == 0
    assert outcome.project is None


def test_missing_file_and_filament_probe():
    state, _clock = _state()
    missing = state.handle(
        {"print": {"command": "project_file", "file": "nope.3mf", "sequence_id": "3"}},
        lambda _n: False,
    )
    assert missing.reports[0]["print"]["result"] == "failed"
    assert state.gcode_state == "IDLE"

    probe = state.handle(
        {
            "print": {
                "command": "ams_filament_setting",
                "sequence_id": "8",
                "ams_id": 255,
                "tray_id": 0,
                "tray_type": "PETG",
                "tray_color": "FF0000",
                "nozzle_temp_min": 220,
                "nozzle_temp_max": 250,
            }
        },
        lambda _n: True,
    )
    assert probe.reports[0]["print"]["result"] == "success"
    assert probe.reports[0]["print"]["sequence_id"] == "8"
    assert probe.spool_dirty is True
    assert state.config.spool.type == "PETG"
    assert state.config.spool.color == "FF0000FF"
    assert state.status_payload()["print"]["ams"]["ams"] == []


def test_pause_resume_stop_and_gcode_heat():
    state, clock = _state()
    state.handle({"print": {"command": "project_file", "file": "A.3mf", "sequence_id": "1"}}, lambda _n: True)
    _arm(state, clock, 0.0)
    clock["now"] = 1.0
    state.tick()
    assert state.gcode_state == "RUNNING"
    state.begin_layers(3)
    clock["now"] = 6.0
    state.tick()
    assert state.mc_percent == 50
    state.handle({"print": {"command": "pause", "sequence_id": "0"}}, lambda _n: True)
    assert state.gcode_state == "PAUSE"
    held = state.mc_percent
    clock["now"] = 50
    state.tick()
    assert state.mc_percent == held
    state.handle({"print": {"command": "resume", "sequence_id": "0"}}, lambda _n: True)
    assert state.gcode_state == "RUNNING"
    state.task_id = "kept-task"
    state.handle({"print": {"command": "stop", "sequence_id": "0"}}, lambda _n: True)
    assert state.gcode_state == "IDLE"
    assert state.gcode_file == ""
    assert state.subtask_name == ""
    assert state.mc_percent == 0
    assert state.layer_num == 0
    assert state.total_layer_num == 0
    assert state.mc_remaining_time == 0
    assert state.stg_cur == -1
    assert state.task_id == "kept-task"
    stopped = state.status_payload()["print"]
    assert stopped["gcode_state"] == "IDLE"
    assert stopped["gcode_file"] == ""
    assert stopped["subtask_name"] == ""
    assert stopped["mc_percent"] == 0
    assert stopped["layer_num"] == 0
    assert stopped["total_layer_num"] == 0
    assert stopped["mc_remaining_time"] == 0
    assert stopped["stg_cur"] == -1

    state.handle({"print": {"command": "gcode_line", "param": "M104 T0 S210", "sequence_id": "4"}}, lambda _n: True)
    state.handle({"print": {"command": "gcode_line", "param": "M140 S60", "sequence_id": "5"}}, lambda _n: True)
    state.handle({"print": {"command": "gcode_line", "param": "M106 P1 S128", "sequence_id": "6"}}, lambda _n: True)
    assert state.nozzle_target == 210
    assert state.bed_target == 60
    assert state.fan_part == 128
    _arm(state, clock, clock["now"])
    clock["now"] += 1
    state.tick()
    assert state.nozzle_temper == 33
    assert state.bed_temper == 33


def test_external_spool_load_and_light():
    state, _clock = _state()
    loaded = state.handle(
        {"print": {"command": "ams_change_filament", "sequence_id": "1", "target": 254, "slot_id": 0}},
        lambda _n: True,
    )
    assert loaded.reports[0]["print"]["result"] == "success"
    assert state.tray_now == "254"
    state.handle(
        {"print": {"command": "ams_change_filament", "sequence_id": "2", "target": 255, "slot_id": 255}},
        lambda _n: True,
    )
    assert state.tray_now == "255"
    light = state.handle(
        {"system": {"command": "ledctrl", "sequence_id": "3", "led_mode": "on", "led_node": "chamber_light"}},
        lambda _n: True,
    )
    assert light.reports[0]["system"]["result"] == "success"
    assert state.light_on is True
    assert state.status_payload()["print"]["lights_report"][0]["mode"] == "on"
