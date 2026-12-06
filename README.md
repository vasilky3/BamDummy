# BamDummy

Local stand-ins for Bambu Lab A1 mini printers, without an AMS. Bambuddy connects to each one the same way it connects to a printer on the LAN: MQTT over TLS on port 8883, implicit FTPS on port 990, a JPEG camera on port 6000, and SSDP on UDP 2021.

`config.yaml` is the printer list. Every printer has its own serial, access code, IP address, ports, nozzle, simulated print duration, and external spool. Uploaded 3MF files live in that printer's FTP root. Each accepted print is also copied to `data/<id>/tasks/` and kept there after Bambuddy deletes the FTP name for the next upload.

## Run

```powershell
cd C:\Users\Vasil\PycharmProjects\BamDummy
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python -m bamdummy
```

Open http://127.0.0.1:8090

The sample file enables one printer at `10.88.0.11` and leaves a second one disabled at `10.88.0.12`. A single printer can instead use `host: 127.0.0.1` if you only need one and do not want the virtual adapter.

## Several printers on one Windows PC

Bambuddy always dials ports 8883, 990, and 6000. Windows allows one listener per local IP on those ports, so each printer needs its own address. `127.0.0.2` is not an extra loopback address on Windows.

From an elevated PowerShell prompt, after the requirements are installed:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\setup-vlan.ps1
```

The script installs the Microsoft KM-TEST Loopback Adapter, names it BamDummy, and assigns `10.88.0.11`, `10.88.0.12`, and so on. Those addresses stay on this PC.

In Bambuddy, discover printers and scan the custom subnet `10.88.0.0/24`, or add each printer by IP, serial, and access code. The sample access code is `12345678` and the sample serial is `03000A000000001`.

Do not end a serial with `391800001`. Bambuddy treats that suffix as its own virtual printer and ignores it. BamDummy also refuses to start a printer with that serial.

Bambuddy's own virtual printer must not listen on `0.0.0.0:8883` or `0.0.0.0:990` at the same time. A wildcard bind takes the port on every address, including `10.88.0.11`.

To put the emulators on the house LAN instead, skip the script and set each `host` to a spare address on the physical network adapter.

## What the emulator does

- Reports an empty AMS list and one external spool (`vt_tray` id 254). `use_ams` jobs are still stored; there is no AMS unit to map.
- Acknowledges commands, including `ams_filament_setting`, with `result: success`, so Bambuddy's developer-mode probe passes.
- Moves a job through PREPARE, RUNNING, and FINISH over `simulate_seconds`. The web UI can pause, resume, stop, fail, set temperatures, light, speed, progress, and errors.
- Rejects `project_file` while a job is PREPARE, RUNNING, or PAUSE, and leaves that job running.
