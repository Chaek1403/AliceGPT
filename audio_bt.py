"""Bluetooth connection and PipeWire/PulseAudio helpers for Yandex Station."""

from __future__ import annotations

import json
import logging
import math
import re
import struct
import subprocess
import time
import wave
from pathlib import Path

log = logging.getLogger("alice_gpt.audio_bt")


def _run(cmd: list[str], timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
    """Run a system command safely without raising on non-zero exit."""
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def is_sink_present(sink_name: str) -> bool:
    """Return True if the PipeWire/PulseAudio sink exists."""
    res = _run(["pactl", "list", "short", "sinks"], timeout=4.0)
    if res.returncode != 0:
        return False
    return any(sink_name in line for line in res.stdout.splitlines())


def is_bt_connected(mac: str) -> bool:
    """Check whether the Bluetooth device is currently connected."""
    res = _run(["bluetoothctl", "info", mac], timeout=4.0)
    return res.returncode == 0 and "Connected: yes" in res.stdout


def ensure_a2dp_profile(mac: str) -> None:
    """Force A2DP high-quality output profile so Station never stays on audio-gateway (0 sinks)."""
    card_name = f"bluez_card.{mac.replace(':', '_')}"
    for profile in (
        "a2dp-duplex",
        "a2dp-duplex-sbc_xq",
        "a2dp-sink",
        "a2dp-sink-sbc_xq",
        "a2dp-sink-sbc",
    ):
        res = _run(["pactl", "set-card-profile", card_name, profile], timeout=4.0)
        if res.returncode == 0:
            log.info("Set Bluetooth card %s profile to %s", card_name, profile)
            return
    log.debug("Could not explicitly set A2DP profile on %s (may already be active)", card_name)


def connect_station(mac: str, sink_name: str, timeout_sec: int = 18) -> bool:
    """Connect to Yandex Station over Bluetooth and wait until PipeWire sink appears."""
    if is_bt_connected(mac):
        ensure_a2dp_profile(mac)
        if is_sink_present(sink_name):
            _run(["pactl", "set-sink-mute", sink_name, "0"], timeout=3.0)
            log.info("Station %s already connected and sink %s is ready", mac, sink_name)
            return True

    log.info("Connecting to Bluetooth device %s...", mac)
    res = _run(["bluetoothctl", "connect", mac], timeout=min(10.0, float(timeout_sec)))
    if res.returncode != 0:
        log.warning("bluetoothctl connect returned %s: %s", res.returncode, res.stderr.strip() or res.stdout.strip())

    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if is_bt_connected(mac):
            ensure_a2dp_profile(mac)
        if is_sink_present(sink_name):
            _run(["pactl", "set-sink-mute", sink_name, "0"], timeout=3.0)
            log.info("PipeWire sink %s is ready", sink_name)
            return True
        time.sleep(0.5)

    log.error("Timed out waiting for PipeWire sink %s", sink_name)
    return False


def disconnect_station(mac: str) -> bool:
    """Disconnect Bluetooth from Yandex Station so it returns to normal idle mode."""
    if not is_bt_connected(mac):
        log.info("Station %s already disconnected", mac)
        return True
    res = _run(["bluetoothctl", "disconnect", mac], timeout=8.0)
    ok = res.returncode == 0
    if ok:
        log.info("Disconnected Bluetooth device %s", mac)
    else:
        log.warning("Failed to disconnect %s: %s", mac, res.stderr.strip() or res.stdout.strip())
    return ok


def _synth_soft_chime_wav(
    wav_path: Path,
    notes: list[tuple[float, float]],
    *,
    gain: float = 0.35,
    overwrite: bool = False,
) -> Path:
    """Synthesize the soft two-tone notification chime WAV."""
    if wav_path.exists() and not overwrite:
        return wav_path

    sample_rate = 44100
    frames: list[bytes] = []

    for freq, duration in notes:
        total_samples = int(sample_rate * duration)
        for i in range(total_samples):
            t = i / sample_rate
            attack = min(1.0, i / (sample_rate * 0.015))
            decay = math.exp(-5.0 * t / duration)
            sample = gain * attack * decay * math.sin(2.0 * math.pi * freq * t)
            frames.append(struct.pack("<h", int(max(-1.0, min(1.0, sample)) * 32767)))

    wav_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"".join(frames))

    log.info("Generated soft chime at %s", wav_path)
    return wav_path


def ensure_chime_wav(wav_path: Path, *, overwrite: bool = False) -> Path:
    """Generate the original soft ascending two-tone wake chime (D5 -> A5)."""
    return _synth_soft_chime_wav(
        wav_path,
        [(587.33, 0.14), (880.00, 0.24)],
        gain=0.35,
        overwrite=overwrite,
    )


def ensure_sleep_chime_wav(wav_path: Path, *, overwrite: bool = False) -> Path:
    """Generate a matching soft descending sleep chime (A5 -> D5)."""
    return _synth_soft_chime_wav(
        wav_path,
        [(880.00, 0.14), (587.33, 0.24)],
        gain=0.32,
        overwrite=overwrite,
    )


def play_chime_to_station(
    sink_name: str,
    wav_path: Path,
    volume_percent: int = 100,
    *,
    is_sleep: bool = False,
) -> bool:
    """Play wake or sleep notification chime strictly into the Bluetooth station sink."""
    if not is_sink_present(sink_name):
        log.warning("Cannot play chime: sink %s not present", sink_name)
        return False

    if is_sleep:
        ensure_sleep_chime_wav(wav_path)
    else:
        ensure_chime_wav(wav_path)

    pa_vol = max(0, min(65536, int(65536 * (volume_percent / 100.0))))
    res = _run(
        ["paplay", f"--device={sink_name}", f"--volume={pa_vol}", str(wav_path)],
        timeout=5.0,
    )
    if res.returncode != 0:
        log.warning("paplay failed: %s", res.stderr.strip())
        return False
    log.info("Played %s chime on %s", "sleep" if is_sleep else "ready", sink_name)
    return True


def get_sink_volume_percent(sink_name: str) -> int | None:
    """Return current sink volume percentage (0..100+), or None if unavailable."""
    res = _run(["pactl", "--format=json", "list", "sinks"], timeout=4.0)
    if res.returncode == 0:
        try:
            sinks = json.loads(res.stdout)
            for sink in sinks:
                if sink.get("name") != sink_name:
                    continue
                vol_map = sink.get("volume") or {}
                pcts: list[int] = []
                for ch in vol_map.values():
                    if not isinstance(ch, dict):
                        continue
                    vp = str(ch.get("value_percent", "")).rstrip("%").strip()
                    if vp.isdigit():
                        pcts.append(int(vp))
                    elif isinstance(ch.get("value"), (int, float)):
                        pcts.append(round((float(ch["value"]) / 65536.0) * 100.0))
                if pcts:
                    return max(0, min(150, round(sum(pcts) / len(pcts))))
        except (ValueError, json.JSONDecodeError, TypeError):
            pass

    res = _run(["pactl", "get-sink-volume", sink_name], timeout=4.0)
    if res.returncode == 0:
        matches = [int(m) for m in re.findall(r"(\d+)\s*%", res.stdout)]
        if matches:
            return max(0, min(150, round(sum(matches) / len(matches))))
    return None


def set_sink_volume_percent(sink_name: str, volume_percent: int, *, unmute: bool = False) -> bool:
    """Set PipeWire/PulseAudio sink volume percentage cleanly if sink exists."""
    if not is_sink_present(sink_name):
        return False
    clamped = max(0, min(100, int(volume_percent)))
    if unmute:
        _run(["pactl", "set-sink-mute", sink_name, "0"], timeout=3.0)
    res = _run(["pactl", "set-sink-volume", sink_name, f"{clamped}%"], timeout=4.0)
    if res.returncode != 0:
        log.warning("Failed to set sink %s volume to %s%%: %s", sink_name, clamped, res.stderr.strip())
        return False
    log.info("Set sink %s volume to %s%%", sink_name, clamped)
    return True
