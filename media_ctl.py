"""MPRIS media player control via playerctl, ignoring our isolated ChatGPT browser."""

from __future__ import annotations

import logging
import re
import subprocess
from typing import Literal

from browser_ctl import _pid_belongs_to_profile
from config import BridgeConfig

log = logging.getLogger("alice_gpt.media")

MediaAction = Literal["pause", "play", "next", "previous"]
VALID_MEDIA_ACTIONS: tuple[str, ...] = ("pause", "play", "next", "previous")
INSTANCE_PID_RE = re.compile(r"\.instance(\d+)$")


def _run_playerctl(args: list[str], timeout: float = 3.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["playerctl", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _is_bridge_player(player_name: str, cfg: BridgeConfig) -> bool:
    match = INSTANCE_PID_RE.search(player_name)
    if match and _pid_belongs_to_profile(int(match.group(1)), cfg.browser_profile_dir):
        return True
    meta = _run_playerctl(["-p", player_name, "metadata", "xesam:url"])
    if meta.returncode == 0 and "chatgpt.com" in meta.stdout.lower():
        return True
    return False


def list_external_players(cfg: BridgeConfig) -> list[tuple[str, str]]:
    """Return list of (player_name, status) excluding our isolated ChatGPT Chromium."""
    res = _run_playerctl(["-l"])
    if res.returncode != 0:
        return []

    players: list[tuple[str, str]] = []
    for raw in res.stdout.splitlines():
        name = raw.strip()
        if not name or _is_bridge_player(name, cfg):
            continue
        st = _run_playerctl(["-p", name, "status"])
        status = st.stdout.strip() if st.returncode == 0 else "Unknown"
        players.append((name, status))
    return players


def run_media_action(action: str, cfg: BridgeConfig) -> dict[str, object]:
    """Execute pause/play/next/previous on active non-bridge MPRIS media players."""
    if action not in VALID_MEDIA_ACTIONS:
        return {"ok": False, "error": f"Unsupported action: {action}"}

    players = list_external_players(cfg)
    if not players:
        log.info("Media action '%s' skipped: no external MPRIS players found", action)
        return {"ok": False, "reason": "no_players"}

    if action == "pause":
        targets = [name for name, st in players if st == "Playing"] or [players[0][0]]
    elif action == "play":
        targets = [name for name, st in players if st == "Paused"][:1] or [players[0][0]]
    else:
        playing = [name for name, st in players if st == "Playing"]
        targets = playing[:1] or [players[0][0]]

    acted: list[str] = []
    for name in targets:
        res = _run_playerctl(["-p", name, action])
        if res.returncode == 0:
            acted.append(name)
        else:
            log.warning("playerctl -p %s %s failed: %s", name, action, res.stderr.strip())

    log.info("Media action '%s' executed on %s", action, acted or targets)
    return {"ok": bool(acted), "action": action, "players": acted}
