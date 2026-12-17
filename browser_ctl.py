"""Isolated Chromium process lifecycle bound to Bluetooth sink and USB mic."""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from config import BridgeConfig

log = logging.getLogger("alice_gpt.browser")

CANDIDATE_BINARIES = (
    "chromium",
    "chromium-browser",
    "google-chrome",
    "google-chrome-stable",
    "brave",
    "brave-browser",
)


def find_browser() -> str | None:
    """Locate an installed Chromium-based browser binary."""
    for name in CANDIDATE_BINARIES:
        path = shutil.which(name)
        if path:
            return path
    return None


def _read_pid(pid_file: Path) -> int | None:
    if not pid_file.exists():
        return None
    try:
        return int(pid_file.read_text(encoding="utf-8").strip())
    except ValueError:
        return None


def _pid_belongs_to_profile(pid: int, profile_dir: Path) -> bool:
    """Verify PID is alive and actually runs our isolated browser profile."""
    cmdline_path = Path(f"/proc/{pid}/cmdline")
    if not cmdline_path.exists():
        return False
    try:
        cmdline = cmdline_path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return False
    return str(profile_dir) in cmdline


def is_browser_running(cfg: BridgeConfig) -> bool:
    """Return True if our isolated ChatGPT browser process is currently active."""
    pid = _read_pid(cfg.pid_file)
    if pid is None:
        return False
    if _pid_belongs_to_profile(pid, cfg.browser_profile_dir):
        return True
    cfg.pid_file.unlink(missing_ok=True)
    return False


def stop_chatgpt_browser(cfg: BridgeConfig) -> bool:
    """Terminate only the isolated ChatGPT browser instance."""
    pid = _read_pid(cfg.pid_file)
    if pid is None:
        return False

    if not _pid_belongs_to_profile(pid, cfg.browser_profile_dir):
        log.info("Stale PID %s does not match profile; removing pid file", pid)
        cfg.pid_file.unlink(missing_ok=True)
        return False

    log.info("Stopping isolated ChatGPT browser (PID %s)...", pid)
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        cfg.pid_file.unlink(missing_ok=True)
        return True

    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline:
        if not _pid_belongs_to_profile(pid, cfg.browser_profile_dir):
            cfg.pid_file.unlink(missing_ok=True)
            log.info("Browser stopped cleanly")
            return True
        time.sleep(0.2)

    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    cfg.pid_file.unlink(missing_ok=True)
    log.info("Browser force-stopped")
    return True


def _get_browser_sink_inputs(cfg: BridgeConfig) -> list[dict[str, Any]]:
    """Return active PulseAudio sink-input objects belonging to our isolated browser."""
    try:
        streams = json.loads(subprocess.check_output(
            ["pactl", "--format=json", "list", "sink-inputs"],
            stderr=subprocess.DEVNULL,
            timeout=2,
        ))
    except FileNotFoundError:
        raise
    except (subprocess.SubprocessError, OSError, json.JSONDecodeError) as exc:
        log.debug("Could not inspect browser playback streams: %s", exc)
        return []

    matched: list[dict[str, Any]] = []
    for stream in streams:
        process_id = stream.get("properties", {}).get("application.process.id", "")
        if not str(process_id).isdecimal():
            continue
        if _pid_belongs_to_profile(int(process_id), cfg.browser_profile_dir):
            matched.append(stream)
    return matched


def has_browser_audio_streams(cfg: BridgeConfig) -> bool:
    """Return True if our isolated browser currently has at least one active playback stream."""
    try:
        return bool(_get_browser_sink_inputs(cfg))
    except FileNotFoundError:
        return False


# The PulseAudio percentage is independent of PipeWire's linear master gain.
# The previous 0.10 floor still left Station speech too quiet.
STATION_VOICE_GAIN_FLOOR = 0.25


def _restore_station_voice_gain(stream: dict, sink_name: str) -> None:
    properties = stream["properties"]
    node_id = str(properties.get("object.id", ""))
    serial = properties.get("object.serial")
    if not node_id.isdecimal() or serial is None:
        return

    nodes = json.loads(subprocess.check_output(
        ["pw-dump", node_id], stderr=subprocess.DEVNULL, timeout=2,
    ))
    for node in nodes:
        info = node.get("info", {})
        props = info.get("props", {})
        if (str(props.get("object.serial")) != str(serial)
                or props.get("target.object") != sink_name
                or props.get("media.class") != "Stream/Output/Audio"):
            continue
        for values in info.get("params", {}).get("Props", []):
            gain = values.get("volume")
            if isinstance(gain, (int, float)) and 0 < gain < STATION_VOICE_GAIN_FLOOR:
                subprocess.run(["pw-cli", "set-param", node_id, "Props",
                                f"{{ volume: {STATION_VOICE_GAIN_FLOOR} }}"],
                               check=True, timeout=2, capture_output=True)
                log.info("Corrected Chromium voice gain on the Station (node %s)", node_id)
                return


def apply_browser_volume(cfg: BridgeConfig, muted_for_routing: set[int] | None = None) -> None:
    """Keep the isolated browser at the configured level on the Station only."""
    muted = muted_for_routing if muted_for_routing is not None else set()
    streams = _get_browser_sink_inputs(cfg)
    muted.intersection_update(stream["index"] for stream in streams)
    if not streams:
        return

    try:
        sinks = json.loads(subprocess.check_output(
            ["pactl", "--format=json", "list", "sinks"],
            stderr=subprocess.DEVNULL,
            timeout=2,
        ))
    except (subprocess.SubprocessError, OSError, json.JSONDecodeError) as exc:
        log.debug("Could not verify the Station output: %s", exc)
        return

    station = next((sink["index"] for sink in sinks if sink["name"] == cfg.bt_sink), None)
    for stream in streams:
        index = str(stream["index"])
        volumes = [channel["value_percent"] for channel in stream.get("volume", {}).values()]
        try:
            if station is None or stream["sink"] != station:
                if muted_for_routing is not None and not stream["mute"]:
                    subprocess.run(["pactl", "set-sink-input-mute", index, "1"],
                                   check=True, timeout=2, capture_output=True)
                    muted.add(stream["index"])
                if any(int(volume.rstrip("%")) > 100 for volume in volumes):
                    subprocess.run(["pactl", "set-sink-input-volume", index, "100%"],
                                   check=True, timeout=2, capture_output=True)
                if station is not None:
                    subprocess.run(["pactl", "move-sink-input", index, cfg.bt_sink],
                                   check=True, timeout=2, capture_output=True)
                continue

            if stream["index"] in muted:
                subprocess.run(["pactl", "set-sink-input-mute", index, "0"],
                               check=True, timeout=2, capture_output=True)
                muted.discard(stream["index"])
            volume = f"{cfg.browser_volume_percent}%"
            if not volumes or any(level != volume for level in volumes):
                subprocess.run(["pactl", "set-sink-input-volume", index, volume],
                               check=True, timeout=2, capture_output=True)
                log.info("Set Chromium voice stream %s on the Station to %s", index, volume)
            if not stream["mute"]:
                _restore_station_voice_gain(stream, cfg.bt_sink)
        except (subprocess.SubprocessError, OSError, json.JSONDecodeError) as exc:
            log.debug("Could not adjust Chromium voice stream %s: %s", index, exc)


def _watch_browser_volume(
    proc: subprocess.Popen[bytes],
    cfg: BridgeConfig,
    on_exit: Callable[[int | None], None] | None = None,
) -> None:
    """Recheck the route and level after playback streams change."""
    muted_for_routing: set[int] = set()
    while proc.poll() is None:
        try:
            apply_browser_volume(cfg, muted_for_routing)
        except FileNotFoundError:
            log.warning("pactl unavailable; could not set browser playback volume")
            proc.wait()
            break

        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass

    if on_exit is not None:
        try:
            on_exit(proc.returncode)
        except Exception:
            log.exception("Error in browser exit callback")


DISPLAY_ENV_KEYS = (
    "WAYLAND_DISPLAY",
    "DISPLAY",
    "XDG_RUNTIME_DIR",
    "XDG_SESSION_TYPE",
    "XDG_CURRENT_DESKTOP",
    "DBUS_SESSION_BUS_ADDRESS",
    "XAUTHORITY",
)


def _inject_graphical_env(env: dict[str, str]) -> None:
    """Populate Wayland/X11 env vars when service booted before desktop session."""
    if env.get("WAYLAND_DISPLAY") and env.get("DISPLAY"):
        return

    try:
        out = subprocess.check_output(
            ["systemctl", "--user", "show-environment"],
            text=True,
            timeout=2,
        )
        for line in out.splitlines():
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            if key in DISPLAY_ENV_KEYS and val and not env.get(key):
                env[key] = val
    except (subprocess.SubprocessError, OSError):
        pass

    runtime_dir = Path(env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    env.setdefault("XDG_RUNTIME_DIR", str(runtime_dir))
    if not env.get("WAYLAND_DISPLAY") and runtime_dir.exists():
        for sock in sorted(runtime_dir.glob("wayland-[0-9]*")):
            if not sock.name.endswith(".lock") and sock.is_socket():
                env["WAYLAND_DISPLAY"] = sock.name
                break


def start_chatgpt_browser(
    cfg: BridgeConfig,
    *,
    login_mode: bool = False,
    target_url: str | None = None,
    on_exit: Callable[[int | None], None] | None = None,
) -> subprocess.Popen[bytes]:
    """Launch isolated minimal Chromium bound to BT sink and configured mic."""
    binary = find_browser()
    if not binary:
        raise RuntimeError(
            "Chromium-based browser not found in PATH. Install with: sudo pacman -S chromium"
        )

    stop_chatgpt_browser(cfg)

    env = os.environ.copy()
    _inject_graphical_env(env)
    if not login_mode:
        # Route ONLY this browser process to Yandex Station + laptop/USB microphone
        env["PULSE_SINK"] = cfg.bt_sink
        # Keep this isolated application's audio from falling back to another output.
        env["PULSE_PROP"] = (env.get("PULSE_PROP", "") + " node.dont-fallback=true").strip()
        env["PULSE_SOURCE"] = cfg.mic_source
        # BlueZ A2DP stalls on 10ms WebRTC buffers; force a stable 60ms buffer
        env["PULSE_LATENCY_MSEC"] = "60"

    url = "https://chatgpt.com/" if login_mode else (target_url or cfg.chatgpt_url)
    args = [
        binary,
        f"--user-data-dir={cfg.browser_profile_dir}",
        f"--load-extension={cfg.extension_dir}",
        "--use-fake-ui-for-media-stream",
        "--audio-buffer-size=2048",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--autoplay-policy=no-user-gesture-required",
        f"--class={'AliceChatGPTLogin' if login_mode else 'AliceChatGPTVoice'}",
    ]

    if not login_mode:
        args.append("--disable-backgrounding-occluded-windows")
    args.append(url)

    log.info(
        "Launching %s (login_mode=%s, sink=%s, wayland=%s, display=%s)",
        binary,
        login_mode,
        env.get("PULSE_SINK", "default"),
        env.get("WAYLAND_DISPLAY", ""),
        env.get("DISPLAY", ""),
    )
    log_path = cfg.pid_file.parent / "chromium.log"
    with log_path.open("wb") as log_file:
        proc = subprocess.Popen(
            args,
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    cfg.pid_file.write_text(str(proc.pid), encoding="utf-8")
    if login_mode:
        threading.Thread(target=proc.wait, daemon=True).start()
    else:
        threading.Thread(target=_watch_browser_volume, args=(proc, cfg, on_exit), daemon=True).start()
    return proc
