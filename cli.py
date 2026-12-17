"""CLI utility to run server, login once to ChatGPT, or test audio/BT locally."""

from __future__ import annotations

import argparse
import logging
import sys
import time

from audio_bt import connect_station, disconnect_station, play_chime_to_station
from browser_ctl import find_browser, start_chatgpt_browser, stop_chatgpt_browser
from config import load_config
from server import SessionManager, normalize_chat_url, run_server
from smarthome import SmartHomeAuthStore

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Alice <-> ChatGPT Voice Bridge CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("serve", help="Run the local webhook HTTP server")
    sub.add_parser("login", help="Open isolated browser in normal mode to log in once")
    sub.add_parser("test-bt", help="Connect Station via Bluetooth and play test chime")
    sub.add_parser("test-start", help="Connect BT and launch ChatGPT voice browser")
    sub.add_parser("test-stop", help="Stop ChatGPT voice browser and disconnect BT")
    sub.add_parser("doctor", help="Check browser, Bluetooth, and PipeWire readiness")
    sub.add_parser("smarthome-info", help="Show OAuth2 & Smart Home values for Yandex Dialogs")
    set_chat_p = sub.add_parser("set-chat", help="Pin a specific ChatGPT chat URL and reset counter")
    set_chat_p.add_argument("url", help="ChatGPT thread URL (https://chatgpt.com/c/...)")

    args = parser.parse_args()
    cfg = load_config()

    if args.cmd in {"serve", "test-bt", "test-start", "test-stop"}:
        missing = [key for key in ("station_mac", "bt_sink", "mic_source")
                   if not getattr(cfg, key).strip()]
        if missing:
            parser.error("Заполните config.local.json: " + ", ".join(missing))

    if args.cmd == "serve":
        run_server(cfg)
        return 0

    if args.cmd == "doctor":
        browser = find_browser()
        mgr = SessionManager(cfg)
        print(f"Browser:   {browser or 'NOT FOUND (install chromium)'}")
        print(f"MAC:       {cfg.station_mac}")
        print(f"BT sink:   {cfg.bt_sink}")
        print(f"Mic src:   {cfg.mic_source}")
        print(f"Profile:   {cfg.browser_profile_dir}")
        print(f"Extension: {cfg.extension_dir}")
        print(f"Chat URL:  {mgr.chat_url}")
        print(f"Calls:     {mgr.call_count}/{cfg.max_calls_per_chat}")
        return 0 if browser else 1

    if args.cmd == "smarthome-info":
        store = SmartHomeAuthStore(cfg.smarthome_auth_file)
        print(f"Client ID:     {store.client_id}")
        print(f"Client Secret: {store.client_secret}")
        print(f"PIN:           {store.pin}")
        return 0

    if args.cmd == "set-chat":
        norm = normalize_chat_url(args.url)
        if not norm:
            print("Invalid ChatGPT thread URL. Expected https://chatgpt.com/c/...", file=sys.stderr)
            return 1
        mgr = SessionManager(cfg)
        mgr.chat_url = norm
        mgr.call_count = 0
        mgr._save_chat_state()
        print(f"Pinned chat URL: {norm} (counter reset to 0/{cfg.max_calls_per_chat})")
        return 0

    if args.cmd == "login":
        print("Opening isolated browser so you can log into ChatGPT once...")
        print("Close the window when finished.")
        proc = start_chatgpt_browser(cfg, login_mode=True)
        proc.wait()
        return 0

    if args.cmd == "test-bt":
        if not connect_station(cfg.station_mac, cfg.bt_sink, cfg.bt_connect_timeout_sec):
            return 1
        time.sleep(0.5)
        return 0 if play_chime_to_station(cfg.bt_sink, cfg.chime_wav_path, cfg.chime_volume_percent) else 1

    if args.cmd == "test-start":
        if not connect_station(cfg.station_mac, cfg.bt_sink, cfg.bt_connect_timeout_sec):
            return 1
        mgr = SessionManager(cfg)
        start_chatgpt_browser(cfg, login_mode=False, target_url=mgr.chat_url)
        return 0

    if args.cmd == "test-stop":
        stop_chatgpt_browser(cfg)
        disconnect_station(cfg.station_mac)
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
