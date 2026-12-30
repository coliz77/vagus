"""Port settings and whole-system battery support for the Eco boot controller.

Only Setup bytes 0x6c/0x6d may be written. This module never reboots;
the controller owns scheduling and the user interface owns restart prompts.
"""
import ctypes
import hashlib
import json
import os
from ctypes import wintypes as W
from datetime import datetime, timezone
from pathlib import Path

from firmware_api import Firmware
from battery_device import read as _read_device_battery


SETUP_NAME = "Setup"
SETUP_GUID = "{EC87D643-EBA4-4BB5-A1E5-3F3E36B20DA9}"
SETUP_LEN = 0x105
PBS_NAME = "AMD_PBS_SETUP"
PBS_GUID = "{A339D746-F678-49B3-9FC7-54CE0F9DF226}"
PBS_LEN = 0x180
PORT_CONTROL = 0x6C
DEVICE0 = 0x6D
DISPLAY_MODE = 0x66
GPU_MODE = 0x86
BACKUPS = Path(__file__).resolve().parent / "backups"
TARGET = "menu Device0 / PCI 0000:00:03.1"
_battery_query = None


class ToolError(RuntimeError):
    pass


def read_variable(api, name, guid, length):
    first = api.read(name, guid)
    second = api.read(name, guid)
    if first != second:
        raise ToolError(f"{name}: changed between two reads")
    data, attrs, error = first
    if error or data is None:
        raise ToolError(f"{name}: read failed, win32_error={error}")
    if len(data) != length:
        raise ToolError(f"{name}: length {len(data)} != {length}")
    if attrs != 7:
        raise ToolError(f"{name}: attributes {attrs} != 7")
    return data


def write_variable(api, name, guid, data):
    ok, error = api.write(name, guid, data, 7)
    if not ok:
        hint = ""
        if error == 19:
            hint = " (ERROR_WRITE_PROTECT; use the BIOS menu or eco-stage.efi)"
        raise ToolError(f"{name}: write failed, win32_error={error}{hint}")
    return error


def decode(setup, pbs):
    return {
        "port_control_0x6c": setup[PORT_CONTROL],
        "device0_0x6d": setup[DEVICE0],
        "display_mode_0x66": setup[DISPLAY_MODE],
        "gpu_mode_0x86": setup[GPU_MODE],
        "pbs_04": pbs[4],
        "pbs_05": pbs[5],
        "pbs_10": pbs[0x10],
        "pbs_34": pbs[0x34],
        "pbs_4e": pbs[0x4E],
    }


def validate(setup, pbs):
    if setup[PORT_CONTROL] not in (0, 1):
        raise ToolError("unexpected Pcie Port Control encoding")
    if setup[DEVICE0] not in (0, 1, 255):
        raise ToolError("unexpected Device0 encoding")
    if setup[DISPLAY_MODE] != 4 or setup[GPU_MODE] != 4:
        raise ToolError("display settings differ from the reviewed baseline")
    if pbs[4] != 4 or pbs[5] != 1:
        raise ToolError("PBS display settings differ from the reviewed baseline")
    if pbs[0x10] != 1 or pbs[0x34] != 1:
        raise ToolError("PBS power settings differ from the reviewed normal-power baseline")


def diff(before, after):
    return [{"offset": f"0x{i:02x}", "before": before[i], "after": after[i]}
            for i in range(len(before)) if before[i] != after[i]]


def backup(setup, pbs, action, expected=None):
    run = BACKUPS / (datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%SZ") + "_" + os.urandom(4).hex())
    run.mkdir(parents=True)
    setup_path = run / "setup-before.bin"
    pbs_path = run / "pbs-before.bin"
    setup_path.write_bytes(setup)
    pbs_path.write_bytes(pbs)
    if expected is not None:
        (run / "setup-expected.bin").write_bytes(expected)
    meta = {
        "time_utc": datetime.now(timezone.utc).isoformat(),
        "action": action,
        "target": TARGET,
        "setup_length": len(setup),
        "setup_sha256": hashlib.sha256(setup).hexdigest(),
        "pbs_sha256": hashlib.sha256(pbs).hexdigest(),
        "setup_before_hex": setup.hex(),
        "pbs_before_hex": pbs.hex(),
        "note": "Full variable images; only Setup 0x6c/0x6d may be changed by this tool.",
    }
    tmp = run / "state.tmp"
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(meta, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, run / "state.json")
    return run


def pnp():
    from device_identity import get_identity
    return get_identity()


class BatteryState(ctypes.Structure):
    _fields_ = [
        ("AcOnLine", ctypes.c_ubyte),
        ("BatteryPresent", ctypes.c_ubyte),
        ("Charging", ctypes.c_ubyte),
        ("Discharging", ctypes.c_ubyte),
        ("Spare1", ctypes.c_ubyte * 3),
        ("Tag", ctypes.c_ubyte),
        ("MaxCapacity", ctypes.c_ulong),
        ("RemainingCapacity", ctypes.c_ulong),
        ("Rate", ctypes.c_ulong),
        ("EstimatedTime", ctypes.c_ulong),
        ("DefaultAlert1", ctypes.c_ulong),
        ("DefaultAlert2", ctypes.c_ulong),
    ]


def decode_battery(state):
    # SYSTEM_BATTERY_STATE declares DWORD Rate but documents signed LONG semantics.
    raw_rate = int(state.Rate)
    rate = ctypes.c_int32(raw_rate).value
    discharging = bool(state.Discharging)
    valid_discharge = (bool(state.BatteryPresent) and discharging and not state.Charging
                       and not state.AcOnLine and -0x80000000 < rate < 0)
    return {
        "state": "OK",
        "ac_online": bool(state.AcOnLine),
        "battery_present": bool(state.BatteryPresent),
        "charging": bool(state.Charging),
        "discharging": discharging,
        "rate_raw_u32": raw_rate,
        "rate_mw": rate,
        "whole_system_discharge_mw": -rate if valid_discharge else None,
        "max_capacity_mwh": int(state.MaxCapacity),
        "remaining_capacity_mwh": int(state.RemainingCapacity),
        "estimated_seconds": int(state.EstimatedTime),
        "note": "Rate is signed (negative means discharge). Whole-system battery rate; not a GPU rail measurement.",
    }


def _system_battery():
    global _battery_query
    try:
        if _battery_query is None:
            query = ctypes.WinDLL("powrprof", use_last_error=True).CallNtPowerInformation
            query.argtypes = [ctypes.c_int, ctypes.c_void_p, W.ULONG, ctypes.c_void_p, W.ULONG]
            query.restype = ctypes.c_int32
            _battery_query = query
        # Local output buffer keeps concurrent status and UI reads independent.
        state = BatteryState()
        status = _battery_query(
            5, None, 0, ctypes.byref(state), ctypes.sizeof(state))
    except Exception as exc:
        return {"state": "UNAVAILABLE", "error": str(exc)}
    if status != 0:
        return {"state": "UNAVAILABLE", "ntstatus": status}
    return decode_battery(state)


def battery():
    """Prefer a direct device reading; use the aggregate cache only as fallback."""
    try:
        record = _read_device_battery()
    except Exception:
        record = None
    if record is not None:
        return record
    record = _system_battery()
    record['source'] = 'system-cache'
    return record


def command_disable(args):
    with Firmware() as api:
        setup = read_variable(api, SETUP_NAME, SETUP_GUID, SETUP_LEN)
        pbs = read_variable(api, PBS_NAME, PBS_GUID, PBS_LEN)
        validate(setup, pbs)
        expected = bytearray(setup)
        expected[PORT_CONTROL] = 1
        expected[DEVICE0] = 0
        expected = bytes(expected)
        changes = diff(setup, expected)
        report = {"operation": "disable-port", "target": TARGET, "before": decode(setup, pbs),
                  "planned_changes": changes, "applied": False}
        if not changes:
            report["result"] = "ALREADY_DISABLED_REQUESTED"
            return report
        if not args.apply:
            report["result"] = "DRY_RUN_NO_WRITE"
            return report
        run = backup(setup, pbs, "disable-port", expected)
        report["backup_directory"] = str(run)
        if read_variable(api, SETUP_NAME, SETUP_GUID, SETUP_LEN) != setup:
            raise ToolError("Setup changed after backup; refusing to write")
        write_variable(api, SETUP_NAME, SETUP_GUID, expected)
        first = read_variable(api, SETUP_NAME, SETUP_GUID, SETUP_LEN)
        second = read_variable(api, SETUP_NAME, SETUP_GUID, SETUP_LEN)
        report["readback_equal"] = first == second
        report["readback_matches_expected"] = first == expected and second == expected
        report["after"] = decode(first, pbs)
        if first != expected or second != expected:
            report["result"] = "READBACK_MISMATCH"
            report["differences"] = diff(expected, first)
            return report
        report["applied"] = True
        report["result"] = "SETTINGS_READBACK_PASS"
        report["note"] = "Not proof of reboot, port training, or power state."
    return report


def select_restore_source(explicit=None):
    if explicit:
        source = Path(explicit)
        meta = json.loads((source / "state.json").read_text(encoding="utf-8"))
        if meta.get("action") != "disable-port":
            raise ToolError("restore requires a disable-port baseline, not a restore-operation backup")
        return source
    for path in sorted(BACKUPS.glob("*/state.json"), reverse=True):
        meta = json.loads(path.read_text(encoding="utf-8"))
        if meta.get("action") == "disable-port":
            return path.parent
    raise ToolError("no disable-port baseline under backups/; do not guess the original values")


def command_restore(args):
    source = select_restore_source(args.backup)
    setup_saved = (source / "setup-before.bin").read_bytes()
    pbs_saved = (source / "pbs-before.bin").read_bytes()
    if len(setup_saved) != SETUP_LEN or len(pbs_saved) != PBS_LEN:
        raise ToolError("backup has an unexpected length")
    meta_path = source / "state.json"
    if meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if meta.get("setup_sha256") != hashlib.sha256(setup_saved).hexdigest():
            raise ToolError("setup-before.bin does not match state.json")
        if meta.get("pbs_sha256") != hashlib.sha256(pbs_saved).hexdigest():
            raise ToolError("pbs-before.bin does not match state.json")
    if setup_saved[PORT_CONTROL] not in (0, 1) or setup_saved[DEVICE0] not in (0, 1, 255):
        raise ToolError("backup port bytes are invalid")
    with Firmware() as api:
        setup = read_variable(api, SETUP_NAME, SETUP_GUID, SETUP_LEN)
        pbs = read_variable(api, PBS_NAME, PBS_GUID, PBS_LEN)
        expected = bytearray(setup)
        expected[PORT_CONTROL] = setup_saved[PORT_CONTROL]
        expected[DEVICE0] = setup_saved[DEVICE0]
        expected = bytes(expected)
        changes = diff(setup, expected)
        report = {"operation": "restore-port", "backup": str(source), "planned_changes": changes, "applied": False}
        if not changes:
            report["result"] = "ALREADY_RESTORED"
            return report
        if setup[PORT_CONTROL] != 1 or setup[DEVICE0] != 0:
            raise ToolError("current Setup does not match the disabled state; refusing to restore")
        if not args.apply:
            report["result"] = "DRY_RUN_NO_WRITE"
            return report
        run = backup(setup, pbs, "restore-port", expected)
        report["backup_directory"] = str(run)
        if read_variable(api, SETUP_NAME, SETUP_GUID, SETUP_LEN) != setup:
            raise ToolError("Setup changed after backup; refusing to write")
        write_variable(api, SETUP_NAME, SETUP_GUID, expected)
        first = read_variable(api, SETUP_NAME, SETUP_GUID, SETUP_LEN)
        second = read_variable(api, SETUP_NAME, SETUP_GUID, SETUP_LEN)
        report["readback_matches_expected"] = first == expected and second == expected
        report["after"] = decode(first, pbs)
        if first != expected or second != expected:
            report["result"] = "READBACK_MISMATCH"
            return report
        report["applied"] = True
        report["result"] = "SETTINGS_READBACK_PASS"
    return report
