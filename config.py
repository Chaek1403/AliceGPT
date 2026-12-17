"""Configuration for Alice-ChatGPT voice bridge."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"


@dataclass
class BridgeConfig:
    """Runtime settings for the local webhook server, Bluetooth, audio, and browser."""

    host: str = "127.0.0.1"
    port: int = 8765

    # Yandex Station Light 2 Bluetooth MAC and PipeWire device names
    station_mac: str = ""
    bt_sink: str = ""
    mic_source: str = ""

    bt_connect_timeout_sec: int = 18
    disconnect_bt_on_stop: bool = False
    chime_volume_percent: int = 80
    browser_volume_percent: int = 150
    station_call_volume_percent: int = 100
    station_fallback_volume_percent: int = 50
    idle_sleep_timeout_sec: int = 45
    browser_idle_close_sec: int = 3600

    chatgpt_url: str = "https://chatgpt.com/"
    max_calls_per_chat: int = 30
    chat_state_file: Path = field(default_factory=lambda: DATA_DIR / "chat_state.json")
    station_volume_state_file: Path = field(default_factory=lambda: DATA_DIR / "station_volume_state.json")
    smarthome_auth_file: Path = field(default_factory=lambda: DATA_DIR / "smarthome_auth.json")
    browser_profile_dir: Path = field(default_factory=lambda: DATA_DIR / "chrome-profile")
    extension_dir: Path = field(default_factory=lambda: BASE_DIR / "extension")
    chime_wav_path: Path = field(default_factory=lambda: DATA_DIR / "chime.wav")
    sleep_chime_wav_path: Path = field(default_factory=lambda: DATA_DIR / "sleep_chime.wav")
    pid_file: Path = field(default_factory=lambda: DATA_DIR / "browser.pid")

    # Optional Yandex Dialogs security filters (leave empty to allow any)
    allowed_skill_id: str = ""
    allowed_user_ids: list[str] = field(default_factory=list)

    # Stop trigger keywords in Yandex Alice utterance
    stop_keywords: tuple[str, ...] = (
        "закрой",
        "закрыть",
        "выключи",
        "выключить",
        "выруби",
        "вырубить",
        "отключи",
        "отключить",
        "стоп",
        "хватит",
        "пока",
    )


def load_config() -> BridgeConfig:
    """Load config defaults and apply optional config.local.json + env overrides."""
    cfg = BridgeConfig()
    local_cfg_path = BASE_DIR / "config.local.json"

    if local_cfg_path.exists():
        raw = json.loads(local_cfg_path.read_text(encoding="utf-8"))
        for key, value in raw.items():
            if not hasattr(cfg, key):
                continue
            current = getattr(cfg, key)
            if isinstance(current, Path):
                setattr(cfg, key, Path(value).expanduser())
            elif isinstance(current, tuple):
                setattr(cfg, key, tuple(value))
            else:
                setattr(cfg, key, value)

    if env_port := os.environ.get("BRIDGE_PORT"):
        cfg.port = int(env_port)
    if env_mac := os.environ.get("STATION_MAC"):
        cfg.station_mac = env_mac
    if env_sink := os.environ.get("BT_SINK"):
        cfg.bt_sink = env_sink
    if env_mic := os.environ.get("MIC_SOURCE"):
        cfg.mic_source = env_mic
    if env_skill := os.environ.get("ALICE_SKILL_ID"):
        cfg.allowed_skill_id = env_skill

    DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    cfg.browser_profile_dir.mkdir(parents=True, exist_ok=True)
    return cfg
