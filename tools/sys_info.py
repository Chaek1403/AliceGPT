#!/usr/bin/env python3
"""Compact system health snapshot for the AliceGPT Flash agent."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def get_battery() -> dict[str, object] | None:
    power_dir = Path("/sys/class/power_supply")
    if not power_dir.exists():
        return None
    for bat in sorted(power_dir.glob("BAT*")):
        cap = _read_text(bat / "capacity")
        status = _read_text(bat / "status")
        if cap is not None:
            return {"percent": int(cap), "status": status or "unknown"}
    return None


def get_cpu_temp_c() -> float | None:
    thermal_dir = Path("/sys/class/thermal")
    if not thermal_dir.exists():
        return None
    temps: list[float] = []
    for zone in thermal_dir.glob("thermal_zone*"):
        ztype = (_read_text(zone / "type") or "").lower()
        raw = _read_text(zone / "temp")
        if raw and raw.lstrip("-").isdigit():
            val = int(raw) / 1000.0
            if 10.0 <= val <= 125.0:
                if any(k in ztype for k in ("x86_pkg", "cpu", "k10temp", "acpitz")):
                    return round(val, 1)
                temps.append(val)
    return round(max(temps), 1) if temps else None


def get_memory_gb() -> dict[str, float]:
    info: dict[str, int] = {}
    raw = _read_text(Path("/proc/meminfo")) or ""
    for line in raw.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        parts = v.strip().split()
        if parts and parts[0].isdigit():
            info[k] = int(parts[0])
    total_kb = info.get("MemTotal", 0)
    avail_kb = info.get("MemAvailable", 0)
    used_kb = max(0, total_kb - avail_kb)
    return {
        "used_gb": round(used_kb / 1048576, 1),
        "total_gb": round(total_kb / 1048576, 1),
        "percent": round((used_kb / total_kb) * 100, 1) if total_kb else 0.0,
    }


def get_top_processes(limit: int = 3) -> list[dict[str, object]]:
    res = subprocess.run(
        ["ps", "-eo", "comm,%cpu,%mem", "--sort=-%cpu", "--no-headers"],
        capture_output=True,
        text=True,
        timeout=2,
        check=False,
    )
    if res.returncode != 0:
        return []
    out: list[dict[str, object]] = []
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        name = parts[0]
        if name == "ps":
            continue
        out.append({"name": name, "cpu": float(parts[1]), "mem": float(parts[2])})
        if len(out) >= limit:
            break
    return out


def get_network_ok() -> bool:
    res = subprocess.run(
        ["ping", "-c", "1", "-W", "1", "1.1.1.1"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=2,
        check=False,
    )
    return res.returncode == 0


def main() -> None:
    load1, load5, _ = os.getloadavg()
    disk = shutil.disk_usage("/")
    payload = {
        "battery": get_battery(),
        "cpu_temp_c": get_cpu_temp_c(),
        "load_1m": round(load1, 2),
        "load_5m": round(load5, 2),
        "cores": os.cpu_count() or 1,
        "ram": get_memory_gb(),
        "disk_free_gb": round(disk.free / (1024**3), 1),
        "net_ok": get_network_ok(),
        "top_cpu": get_top_processes(3),
    }
    print(json.dumps(payload, ensure_ascii=False))


if __name__ == "__main__":
    main()
