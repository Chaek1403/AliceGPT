#!/usr/bin/env python3
"""Fast launcher and process controller for desktop apps."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DESKTOP_DIRS = (
    Path("/usr/share/applications"),
    Path.home() / ".local/share/applications",
    Path("/var/lib/flatpak/exports/share/applications"),
    Path.home() / ".local/share/flatpak/exports/share/applications",
)

KNOWN_APPS: dict[str, dict[str, object]] = {
    "telegram": {
        "cmd": ["Telegram"],
        "exe_names": ["telegram", "telegram-desktop"],
        "quit_cmd": ["Telegram", "-quit"],
        "aliases": ["tg", "телеграм", "телега", "телеграмм"],
    },
    "firefox": {
        "cmd": ["firefox"],
        "exe_names": ["firefox"],
        "aliases": ["browser", "браузер", "фаерфокс", "лиса"],
    },
    "dolphin": {
        "cmd": ["dolphin"],
        "exe_names": ["dolphin"],
        "aliases": ["explorer", "files", "проводник", "файлы", "дельфин"],
    },
    "codex": {
        "cmd": ["chatgpt"],
        "exe_names": ["chatgpt"],
        "cmdline_must_have": ".config/Codex",
        "aliases": ["кодекс", "chatgpt-app"],
    },
    "roblox": {
        "cmd": ["flatpak", "run", "org.vinegarhq.Sober"],
        "exe_names": ["sober"],
        "quit_cmd": ["flatpak", "kill", "org.vinegarhq.Sober"],
        "aliases": ["sober", "роблокс", "собер"],
    },
    "discord": {
        "cmd": ["discord"],
        "exe_names": ["discord", "vesktop"],
        "aliases": ["дискорд", "дс", "vesktop"],
    },
    "wordcraft": {
        "cmd": ["wordcraft"],
        "exe_names": ["wordcraft"],
        "aliases": ["вордкрафт"],
    },
    "gridcraft": {
        "cmd": ["gridcraft"],
        "exe_names": ["gridcraft"],
        "aliases": ["гридкрафт"],
    },
    "deckcraft": {
        "cmd": ["deckcraft"],
        "exe_names": ["deckcraft"],
        "aliases": ["деккрафт", "backcraft", "бэккрафт", "беккрафт"],
    },
    "steam": {
        "cmd": ["steam"],
        "exe_names": ["steam"],
        "quit_cmd": ["steam", "-shutdown"],
        "aliases": ["стим"],
    },
}

INTERPRETERS = frozenset({
    "python", "python3", "bash", "sh", "zsh", "fish",
    "node", "nodejs", "deno", "bun", "perl", "ruby",
})

PROTECTED_MARKERS = (
    str(BASE_DIR),
    "agentapi",
    "alice-gpt",
    "Astra",
)


def _graphical_env() -> dict[str, str]:
    env = os.environ.copy()
    runtime_dir = Path(env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    env.setdefault("XDG_RUNTIME_DIR", str(runtime_dir))
    if not env.get("WAYLAND_DISPLAY") and runtime_dir.exists():
        for sock in sorted(runtime_dir.glob("wayland-[0-9]*")):
            if not sock.name.endswith(".lock") and sock.is_socket():
                env["WAYLAND_DISPLAY"] = sock.name
                break
    env.setdefault("DISPLAY", ":1")
    return env


def _resolve_known(query: str) -> tuple[str, dict[str, object]] | None:
    q = query.strip().lower()
    if q in KNOWN_APPS:
        return q, KNOWN_APPS[q]
    for name, spec in KNOWN_APPS.items():
        aliases = spec.get("aliases", [])
        if any(q == str(a).lower() for a in aliases):
            return name, spec
    return None


def _clean_exec_tokens(exec_line: str) -> list[str]:
    tokens = shlex.split(exec_line)
    cleaned: list[str] = []
    skip_next = False
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        if tok in ("@@u", "@@"):
            continue
        if re.fullmatch(r"%[a-zA-Z]", tok):
            continue
        cleaned.append(tok)
    return cleaned


def _search_desktop(query: str) -> tuple[str, list[str], str] | None:
    q = query.strip().lower()
    candidates: list[tuple[int, str, list[str], str]] = []
    for base in DESKTOP_DIRS:
        if not base.exists():
            continue
        for desktop in base.glob("*.desktop"):
            try:
                text = desktop.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            name = ""
            exec_line = ""
            no_display = False
            in_entry = False
            for line in text.splitlines():
                s = line.strip()
                if s.startswith("["):
                    in_entry = (s == "[Desktop Entry]")
                    continue
                if not in_entry or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                if k == "Name" and not name:
                    name = v.strip()
                elif k == "Exec" and not exec_line:
                    exec_line = v.strip()
                elif k == "NoDisplay" and v.strip().lower() == "true":
                    no_display = True
            if no_display or not exec_line:
                continue

            stem = desktop.stem.lower()
            lname = name.lower()
            score = 0
            if q == lname or q == stem:
                score = 100
            elif q in lname:
                score = 70
            elif q in stem:
                score = 50
            if score > 0:
                cmd = _clean_exec_tokens(exec_line)
                if cmd:
                    proc_hint = Path(cmd[0]).name
                    candidates.append((score, name or desktop.stem, cmd, proc_hint))

    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        _, disp_name, cmd, proc_hint = candidates[0]
        return disp_name, cmd, proc_hint

    binary = shutil.which(query.strip())
    if binary:
        return Path(binary).name, [binary], Path(binary).name
    return None


def _spawn(cmd: list[str]) -> int:
    proc = subprocess.Popen(
        cmd,
        env=_graphical_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return proc.pid


def _find_matching_pids(
    exe_names: list[str],
    *,
    cmdline_must_have: str | None = None,
) -> list[int]:
    """Match only main GUI app processes by exact executable name, never scripts."""
    wanted = {name.lower() for name in exe_names if name}
    pids: list[int] = []
    self_pid = os.getpid()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == self_pid:
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        argv = [part.decode("utf-8", errors="ignore") for part in raw.split(b"\x00") if part]
        if not argv:
            continue
        argv0_name = Path(argv[0]).name.lower()
        # Never touch Python/shell/Node scripts or sub-processes (--type=renderer/gpu/etc.)
        if argv0_name in INTERPRETERS or argv0_name.startswith("python"):
            continue
        if any(arg.startswith("--type=") or arg == "-contentproc" for arg in argv[1:]):
            continue

        cmdline = " ".join(argv)
        if any(marker in cmdline for marker in PROTECTED_MARKERS):
            continue
        if cmdline_must_have and cmdline_must_have not in cmdline:
            continue

        exe_match = argv0_name in wanted
        if not exe_match:
            try:
                real_exe = Path(os.readlink(entry / "exe")).name.lower()
                exe_match = real_exe in wanted
            except OSError:
                pass
        if exe_match:
            pids.append(pid)
    return pids


def _close_pids(pids: list[int]) -> int:
    closed = 0
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
            closed += 1
        except OSError:
            pass
    return closed


def cmd_open(query: str) -> dict[str, object]:
    known = _resolve_known(query)
    if known:
        name, spec = known
        cmd = list(spec["cmd"])  # type: ignore[arg-type]
        if cmd[0] != "flatpak" and not shutil.which(cmd[0]):
            return {"ok": False, "error": f"binary_missing:{cmd[0]}", "app": name}
        pid = _spawn(cmd)
        return {"ok": True, "action": "open", "app": name, "pid": pid}

    found = _search_desktop(query)
    if not found:
        return {"ok": False, "action": "open", "error": "not_found", "query": query}
    disp_name, cmd, _ = found
    pid = _spawn(cmd)
    return {"ok": True, "action": "open", "app": disp_name, "pid": pid, "discovered": True}


def cmd_close(query: str) -> dict[str, object]:
    known = _resolve_known(query)
    if known:
        name, spec = known
        exe_names = list(spec["exe_names"])  # type: ignore[arg-type]
        must_have = spec.get("cmdline_must_have")
        pids = _find_matching_pids(
            exe_names,
            cmdline_must_have=str(must_have) if must_have else None,
        )
        if not pids:
            return {"ok": False, "action": "close", "app": name, "error": "not_running"}

        quit_cmd = spec.get("quit_cmd")
        if quit_cmd:
            subprocess.run(
                list(quit_cmd),  # type: ignore[arg-type]
                env=_graphical_env(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
            return {"ok": True, "action": "close", "app": name, "method": "graceful_quit"}

        closed = _close_pids(pids)
        return {"ok": True, "action": "close", "app": name, "closed_pids": closed}

    found = _search_desktop(query)
    exe_names = [found[2], query.strip()] if found else [query.strip()]
    disp_name = found[0] if found else query.strip()
    pids = _find_matching_pids(exe_names)
    if not pids:
        return {"ok": False, "action": "close", "app": disp_name, "error": "not_running"}
    closed = _close_pids(pids)
    return {"ok": True, "action": "close", "app": disp_name, "closed_pids": closed}


def cmd_running() -> dict[str, object]:
    """Return compact list of currently running user GUI applications (no system daemons)."""
    running: list[str] = []
    for name, spec in KNOWN_APPS.items():
        exe_names = list(spec["exe_names"])  # type: ignore[arg-type]
        must_have = spec.get("cmdline_must_have")
        if _find_matching_pids(exe_names, cmdline_must_have=str(must_have) if must_have else None):
            running.append(name)

    # Also catch other user desktop apps (excluding known system/desktop-env services)
    ignored_bins = {
        "plasmashell", "kwin_wayland", "kwin_x11", "kded6", "ksmserver",
        "kactivitymanagerd", "kglobalacceld", "kwalletd6", "org_kde_powerdevil",
        "polkit-kde-authentication-agent-1", "xdg-desktop-portal", "xdg-desktop-portal-kde",
        "pipewire", "wireplumber", "pulseaudio", "ibus-daemon", "fcitx5",
        "chromium", "chrome", "antigravity", "language_server_linux_x64",
    }
    known_exes = {
        str(e).lower()
        for spec in KNOWN_APPS.values()
        for e in spec["exe_names"]  # type: ignore[attr-defined]
    }
    desktop_bins: dict[str, str] = {}
    for base in DESKTOP_DIRS:
        if not base.exists():
            continue
        for desktop in base.glob("*.desktop"):
            try:
                text = desktop.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            disp_name = ""
            exec_line = ""
            no_display = False
            in_entry = False
            for line in text.splitlines():
                s = line.strip()
                if s.startswith("["):
                    in_entry = (s == "[Desktop Entry]")
                    continue
                if not in_entry or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                if k == "Name" and not disp_name:
                    disp_name = v.strip()
                elif k == "Exec" and not exec_line:
                    exec_line = v.strip()
                elif k == "NoDisplay" and v.strip().lower() == "true":
                    no_display = True
            if no_display or not exec_line:
                continue
            tokens = _clean_exec_tokens(exec_line)
            if tokens:
                bname = Path(tokens[0]).name.lower()
                if bname not in known_exes and bname not in ignored_bins and bname not in INTERPRETERS:
                    desktop_bins.setdefault(bname, disp_name or bname)

    if desktop_bins:
        extra_found: set[str] = set()
        for bname, disp_name in desktop_bins.items():
            if _find_matching_pids([bname]):
                extra_found.add(disp_name)
        running.extend(sorted(extra_found))

    return {"ok": True, "running": running}


def cmd_newtab() -> dict[str, object]:
    if not shutil.which("firefox"):
        return {"ok": False, "action": "newtab", "error": "firefox_not_found"}
    pid = _spawn(["firefox", "--new-tab", "about:newtab"])
    return {"ok": True, "action": "newtab", "app": "firefox", "pid": pid}


def main() -> int:
    if len(sys.argv) < 2:
        print(json.dumps({"ok": False, "error": "usage: app_ctl.py <open|close|newtab|list> [app]"}, ensure_ascii=False))
        return 1

    action = sys.argv[1].strip().lower()
    if action == "list":
        print(json.dumps({"ok": True, "apps": sorted(KNOWN_APPS.keys())}, ensure_ascii=False))
        return 0
    if action == "running":
        print(json.dumps(cmd_running(), ensure_ascii=False))
        return 0
    if action == "newtab":
        res = cmd_newtab()
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if len(sys.argv) < 3:
        print(json.dumps({"ok": False, "error": "missing_app_name"}, ensure_ascii=False))
        return 1

    query = " ".join(sys.argv[2:]).strip()
    if action == "open":
        res = cmd_open(query)
    elif action == "close":
        res = cmd_close(query)
    else:
        res = {"ok": False, "error": f"unsupported_action:{action}"}

    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
