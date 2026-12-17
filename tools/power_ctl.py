#!/usr/bin/env python3
"""Immediate or delayed system power control with active timer listing and cancellation."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
TIMERS_FILE = BASE_DIR / "data" / "power_timers.json"

ACTION_MAP = {
    "off": "poweroff",
    "poweroff": "poweroff",
    "shutdown": "poweroff",
    "sleep": "suspend",
    "suspend": "suspend",
    "reboot": "reboot",
    "restart": "reboot",
}


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _load_timers() -> list[dict[str, object]]:
    if not TIMERS_FILE.exists():
        return []
    try:
        raw = json.loads(TIMERS_FILE.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            return []
    except (OSError, json.JSONDecodeError):
        return []

    now = time.time()
    alive: list[dict[str, object]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        pid = int(item.get("pid") or 0)
        trigger_at = float(item.get("trigger_at") or 0)
        if _is_pid_alive(pid) and trigger_at > now - 2:
            alive.append(item)
    if len(alive) != len(raw):
        _save_timers(alive)
    return alive


def _save_timers(timers: list[dict[str, object]]) -> None:
    TIMERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = TIMERS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(timers, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(TIMERS_FILE)


def cmd_list() -> dict[str, object]:
    now = time.time()
    timers = _load_timers()
    out: list[dict[str, object]] = []
    for t in timers:
        rem_sec = max(0, int(round(float(t["trigger_at"]) - now)))
        out.append({
            "id": t["id"],
            "action": t["action"],
            "remaining_sec": rem_sec,
            "remaining_min": round(rem_sec / 60.0, 1),
            "trigger_at": datetime.fromtimestamp(float(t["trigger_at"])).strftime("%H:%M:%S"),
        })
    return {"ok": True, "timers": out}


def cmd_cancel(target: str | None) -> dict[str, object]:
    timers = _load_timers()
    if not timers:
        return {"ok": True, "cancelled": [], "remaining": 0}

    target_norm = (target or "all").strip().lower()
    cancelled: list[dict[str, object]] = []
    kept: list[dict[str, object]] = []

    for t in timers:
        match = target_norm == "all" or str(t["id"]) == target_norm or str(t["action"]).lower() == target_norm
        if match:
            try:
                os.kill(int(t["pid"]), signal.SIGTERM)
            except OSError:
                pass
            cancelled.append({"id": t["id"], "action": t["action"]})
        else:
            kept.append(t)

    _save_timers(kept)
    return {"ok": True, "cancelled": cancelled, "remaining": len(kept)}


def cmd_schedule(verb: str, minutes: float) -> dict[str, object]:
    # Give the voice bridge ~4s to deliver confirmation before immediate poweroff/suspend
    delay_sec = max(4, int(round(minutes * 60)))
    timers = _load_timers()
    next_id = max((int(t.get("id") or 0) for t in timers), default=0) + 1
    trigger_at = time.time() + delay_sec

    cmd = [
        sys.executable,
        "-c",
        (
            "import time, subprocess; "
            f"time.sleep({delay_sec}); "
            f"subprocess.run(['systemctl', {verb!r}], check=False)"
        ),
    ]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    entry = {
        "id": next_id,
        "pid": proc.pid,
        "action": verb,
        "delay_sec": delay_sec,
        "trigger_at": trigger_at,
    }
    timers.append(entry)
    _save_timers(timers)

    return {
        "ok": True,
        "id": next_id,
        "action": verb,
        "delay_minutes": minutes,
        "delay_sec": delay_sec,
        "trigger_at": datetime.fromtimestamp(trigger_at).strftime("%H:%M:%S"),
    }


def main() -> int:
    if len(sys.argv) < 2:
        print(json.dumps({"ok": False, "error": "usage: power_ctl.py <off|sleep|reboot|list|cancel> [arg]"}, ensure_ascii=False))
        return 1

    raw_action = sys.argv[1].strip().lower()
    if raw_action in ("list", "status"):
        print(json.dumps(cmd_list(), ensure_ascii=False))
        return 0

    if raw_action == "cancel":
        target = sys.argv[2] if len(sys.argv) >= 3 else "all"
        print(json.dumps(cmd_cancel(target), ensure_ascii=False))
        return 0

    verb = ACTION_MAP.get(raw_action)
    if not verb:
        print(json.dumps({"ok": False, "error": f"unsupported_action:{raw_action}"}, ensure_ascii=False))
        return 1

    minutes = 0.0
    if len(sys.argv) >= 3:
        try:
            minutes = max(0.0, float(sys.argv[2]))
        except ValueError:
            print(json.dumps({"ok": False, "error": f"invalid_minutes:{sys.argv[2]}"}, ensure_ascii=False))
            return 1

    print(json.dumps(cmd_schedule(verb, minutes), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
