"""Lightweight HTTP server and session orchestrator for Alice <-> ChatGPT Voice."""

from __future__ import annotations

import json
import logging
import re
import signal
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from agent_bridge import AntigravityWorker
from audio_bt import (
    connect_station,
    disconnect_station,
    get_sink_volume_percent,
    is_bt_connected,
    is_sink_present,
    play_chime_to_station,
    set_sink_volume_percent,
)
from browser_ctl import (
    apply_browser_volume,
    has_browser_audio_streams,
    is_browser_running,
    start_chatgpt_browser,
    stop_chatgpt_browser,
)
from config import BridgeConfig, load_config
from media_ctl import run_media_action
from smarthome import (
    SmartHomeAuthStore,
    build_redirect_url,
    devices_list_payload,
    devices_query_payload,
    extract_client_credentials,
    handle_devices_action,
    parse_form_body,
    render_authorize_html,
    strip_smarthome_prefix,
)

log = logging.getLogger("alice_gpt.server")

CHAT_THREAD_RE = re.compile(r"^/c/([A-Za-z0-9-]+)")


def normalize_chat_url(raw_url: str | None) -> str | None:
    """Extract canonical https://chatgpt.com/c/<id> URL, or return None if not a thread URL."""
    if not raw_url or not isinstance(raw_url, str):
        return None
    parsed = urlparse(raw_url.strip())
    if parsed.scheme != "https" or parsed.netloc not in ("chatgpt.com", "www.chatgpt.com"):
        return None
    match = CHAT_THREAD_RE.match(parsed.path)
    if not match:
        return None
    thread_id = match.group(1)
    if thread_id.startswith("local-"):
        return None
    return f"https://chatgpt.com/c/{thread_id}"


class SessionManager:
    """Thread-safe coordinator for Bluetooth, browser lifecycle, and voice state."""

    def __init__(self, cfg: BridgeConfig, *, start_janitor: bool = True) -> None:
        self.cfg = cfg
        self._lock = threading.Lock()
        self._volume_lock = threading.Lock()
        self.mode: str = "idle"  # idle | starting | voice | login
        self.session_seq: int = 0
        self.pending_voice_text: tuple[int, str] | None = None
        self.agent_tasks_pending = 0
        self.rotate_seq: int = 0
        self._rotating_from_url: str | None = None
        self.voice_ready: bool = False
        self.chime_played: bool = False
        self.last_error: str | None = None
        self.chat_url: str = cfg.chatgpt_url
        self.call_count: int = 0
        self.last_activity_at: float = time.monotonic()
        self.agent_worker = AntigravityWorker(cfg.chat_state_file.parent / "agent_state.json")
        self._load_chat_state()
        self.restore_station_volume("startup")
        if start_janitor:
            threading.Thread(target=self._idle_browser_janitor, daemon=True).start()

    def close_idle_browser_if_expired(self, now: float | None = None) -> bool:
        """Close the background Chromium process if unused longer than browser_idle_close_sec."""
        limit = self.cfg.browser_idle_close_sec
        if limit <= 0:
            return False
        current = time.monotonic() if now is None else now
        with self._lock:
            if self.mode != "idle":
                return False
            if current - self.last_activity_at < limit:
                return False
            if not is_browser_running(self.cfg):
                return False
        log.info("Closing idle ChatGPT browser after %ss of inactivity", limit)
        stop_chatgpt_browser(self.cfg)
        return True

    def _load_volume_state(self) -> dict[str, Any]:
        path = self.cfg.station_volume_state_file
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Could not read %s: %s", path, exc)
            return {}

    def _save_volume_state(self, payload: dict[str, Any]) -> None:
        path = self.cfg.station_volume_state_file
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    def boost_station_volume(self) -> None:
        """Save current Station Bluetooth volume (once) and crank it to call max."""
        with self._volume_lock:
            if not is_sink_present(self.cfg.bt_sink):
                return
            state = self._load_volume_state()
            if not state.get("boosted"):
                current_vol = get_sink_volume_percent(self.cfg.bt_sink)
                if current_vol is None or current_vol < 0 or current_vol > 100:
                    saved_vol = self.cfg.station_fallback_volume_percent
                else:
                    saved_vol = current_vol
                self._save_volume_state({"boosted": True, "saved_volume_percent": saved_vol})
                log.info("Saved Station volume %s%% before call boost", saved_vol)
            set_sink_volume_percent(self.cfg.bt_sink, self.cfg.station_call_volume_percent, unmute=True)

    def restore_station_volume(self, reason: str = "") -> bool:
        """Restore previously saved Station volume (or fallback) once after call ends/crashes."""
        with self._volume_lock:
            state = self._load_volume_state()
            if not state.get("boosted"):
                return False
            raw_saved = state.get("saved_volume_percent")
            if isinstance(raw_saved, int) and 0 <= raw_saved <= 100:
                target_vol = raw_saved
            else:
                target_vol = self.cfg.station_fallback_volume_percent

            restored = False
            if is_sink_present(self.cfg.bt_sink):
                restored = set_sink_volume_percent(self.cfg.bt_sink, target_vol)
            if restored:
                log.info("Restored Station volume to %s%% (%s)", target_vol, reason or "call_end")
            else:
                log.info("Station sink absent on restore (%s); clearing boost state", reason or "call_end")
            self._save_volume_state({"boosted": False, "last_restored_percent": target_vol})
            return restored

    def handle_browser_exit(self, expected_seq: int, returncode: int | None) -> None:
        """Recover cleanly and restore Station volume if browser crashes/exits during a call."""
        should_restore = False
        with self._lock:
            if self.session_seq == expected_seq and self.mode in ("starting", "voice"):
                log.warning("ChatGPT browser exited unexpectedly during %s (code=%s)", self.mode, returncode)
                self.mode = "idle"
                self.pending_voice_text = None
                self.voice_ready = False
                self.chime_played = False
                self.last_error = f"Browser exited unexpectedly (code={returncode})"
                should_restore = True
        if should_restore:
            self.restore_station_volume("browser_exit")

    def _idle_browser_janitor(self) -> None:
        while True:
            time.sleep(15)
            try:
                stale_seq: int | None = None
                with self._lock:
                    if self.mode == "voice" and not is_browser_running(self.cfg):
                        stale_seq = self.session_seq
                if stale_seq is not None:
                    self.handle_browser_exit(stale_seq, None)
                self.close_idle_browser_if_expired()
            except Exception:
                log.exception("Error in idle browser janitor")

    def _load_chat_state(self) -> None:
        path = self.cfg.chat_state_file
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Could not read %s: %s", path, exc)
            return

        saved_url = normalize_chat_url(data.get("chat_url"))
        self.chat_url = saved_url or self.cfg.chatgpt_url
        raw_count = data.get("call_count", 0)
        self.call_count = max(0, int(raw_count)) if isinstance(raw_count, int) else 0

    def _save_chat_state(self) -> None:
        path = self.cfg.chat_state_file
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        payload = {
            "chat_url": self.chat_url,
            "call_count": self.call_count,
        }
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "mode": self.mode,
                "session_seq": self.session_seq,
                "agent_task_pending": self.agent_tasks_pending > 0,
                "voice_text_pending": (
                    self.mode == "voice" and self.pending_voice_text is not None
                    and self.pending_voice_text[0] == self.session_seq
                ),
                "need_new_chat": self.rotate_seq == self.session_seq and self.rotate_seq > 0,
                "chat_url": self.chat_url,
                "call_count": self.call_count,
                "max_calls_per_chat": self.cfg.max_calls_per_chat,
                "idle_sleep_timeout_sec": self.cfg.idle_sleep_timeout_sec,
                "voice_ready": self.voice_ready,
                "browser_running": is_browser_running(self.cfg),
                "browser_has_audio": has_browser_audio_streams(self.cfg),
                "bt_connected": is_bt_connected(self.cfg.station_mac),
                "sink_present": is_sink_present(self.cfg.bt_sink),
                "last_error": self.last_error,
            }

    def start_voice_async(self) -> None:
        """Kick off Bluetooth connection and start or reuse isolated ChatGPT browser."""
        with self._lock:
            if self.mode == "starting":
                log.info("Voice session is already starting")
                return
            self.pending_voice_text = None
            self.agent_tasks_pending = 0
            self.session_seq += 1
            seq = self.session_seq
            self.mode = "starting"
            self.voice_ready = False
            self.chime_played = False
            self.last_error = None
            self.last_activity_at = time.monotonic()

            if self.call_count >= self.cfg.max_calls_per_chat:
                log.info(
                    "Call limit reached (%s/%s); rotating to a fresh ChatGPT chat",
                    self.call_count,
                    self.cfg.max_calls_per_chat,
                )
                self._rotating_from_url = normalize_chat_url(self.chat_url)
                self.chat_url = self.cfg.chatgpt_url
                self.call_count = 0
                self.rotate_seq = seq
                self._save_chat_state()
            else:
                self.rotate_seq = 0
                self._rotating_from_url = None

            launch_url = self.chat_url

        threading.Thread(target=self._run_start_voice, args=(seq, launch_url), daemon=True).start()

    def _run_start_voice(self, seq: int, launch_url: str) -> None:
        try:
            ok = connect_station(
                self.cfg.station_mac,
                self.cfg.bt_sink,
                timeout_sec=self.cfg.bt_connect_timeout_sec,
            )
            if not ok:
                with self._lock:
                    if self.session_seq == seq:
                        self.mode = "idle"
                        self.last_error = "Bluetooth sink did not appear in time"
                return

            with self._lock:
                # Session could have been cancelled or superseded while Bluetooth connected
                if self.mode != "starting" or self.session_seq != seq:
                    return
                self.mode = "voice"

            self.boost_station_volume()

            if is_browser_running(self.cfg):
                log.info("Reusing existing isolated ChatGPT browser for session_seq=%s", seq)
                try:
                    apply_browser_volume(self.cfg)
                except FileNotFoundError:
                    pass
                return

            start_chatgpt_browser(
                self.cfg,
                login_mode=False,
                target_url=launch_url,
                on_exit=lambda rc, s=seq: self.handle_browser_exit(s, rc),
            )
        except Exception as exc:
            log.exception("Failed to start voice session")
            with self._lock:
                if self.session_seq == seq:
                    self.mode = "idle"
                    self.last_error = str(exc)
            self.restore_station_volume("start_error")

    def stop_voice_async(self) -> None:
        """Stop ChatGPT browser and disconnect Bluetooth in background."""
        with self._lock:
            self.mode = "idle"
            self.pending_voice_text = None
            self.voice_ready = False
            self.chime_played = False
        threading.Thread(target=self._run_stop_voice, daemon=True).start()

    def _run_stop_voice(self) -> None:
        try:
            stop_chatgpt_browser(self.cfg)
            self.restore_station_volume("stop_voice")
            if self.cfg.disconnect_bt_on_stop:
                disconnect_station(self.cfg.station_mac)
        except Exception as exc:
            log.exception("Failed to stop voice session")
            with self._lock:
                self.last_error = str(exc)
            self.restore_station_volume("stop_voice_error")

    def mark_voice_ready(self, raw_url: str | None = None) -> bool:
        """Mark voice mode active, increment call counter once per session, and chime."""
        should_chime = False
        with self._lock:
            if self.mode != "voice":
                return False
            self.voice_ready = True
            self.last_activity_at = time.monotonic()
            if not self.chime_played:
                self.chime_played = True
                should_chime = True
                self.call_count += 1
                self._maybe_update_chat_url_locked(raw_url)
                self._save_chat_state()
                log.info(
                    "Voice call #%s/%s started (chat_url=%s)",
                    self.call_count,
                    self.cfg.max_calls_per_chat,
                    self.chat_url,
                )

        if should_chime:
            def _boost_and_chime() -> None:
                self.boost_station_volume()
                play_chime_to_station(self.cfg.bt_sink, self.cfg.chime_wav_path, self.cfg.chime_volume_percent)

            threading.Thread(target=_boost_and_chime, daemon=True).start()
        return True

    def _maybe_update_chat_url_locked(self, raw_url: str | None) -> bool:
        norm = normalize_chat_url(raw_url)
        if not norm:
            return False
        if self.rotate_seq == self.session_seq and norm == self._rotating_from_url:
            return False
        if self.rotate_seq == self.session_seq:
            self.rotate_seq = 0
            self._rotating_from_url = None
        if norm != self.chat_url:
            self.chat_url = norm
            return True
        return False

    def update_chat_url(self, raw_url: str | None) -> str | None:
        """Persist current ChatGPT thread URL reported by the browser extension."""
        with self._lock:
            self.last_activity_at = time.monotonic()
            changed = self._maybe_update_chat_url_locked(raw_url)
            if changed:
                self._save_chat_state()
                log.info("Pinned active ChatGPT thread URL: %s", self.chat_url)
            return self.chat_url

    def mark_rotated(self) -> None:
        """Clear pending rotation flag once browser navigated to fresh chat root."""
        with self._lock:
            if self.rotate_seq == self.session_seq:
                self.rotate_seq = 0
                self._rotating_from_url = None

    def report_voice_error(self, reason: str) -> None:
        should_restore = False
        with self._lock:
            self.last_error = reason
            if self.mode in ("starting", "voice"):
                self.mode = "idle"
                self.pending_voice_text = None
                self.voice_ready = False
                self.chime_played = False
                should_restore = True
        log.warning("Browser extension reported issue: %s", reason)
        if should_restore:
            threading.Thread(
                target=self.restore_station_volume,
                args=(f"voice_error:{reason}",),
                daemon=True,
            ).start()

    def submit_agent_task_async(self, task_text: str, expected_seq: int | None = None) -> bool:
        """Run an Antigravity Flash task in background and queue reply into active voice call."""
        with self._lock:
            seq = self.session_seq
            if self.mode != "voice" or not self.voice_ready or (expected_seq is not None and expected_seq != seq):
                return False
            self.agent_tasks_pending += 1
            self.last_activity_at = time.monotonic()

        def _worker() -> None:
            try:
                reply = self.agent_worker.run_task(task_text)
                formatted = f"Ответ от агента: {reply}"
            except Exception:
                log.exception("Agent task failed")
                formatted = "Ответ от агента: не удалось выполнить задачу."

            with self._lock:
                if self.session_seq == seq:
                    self.agent_tasks_pending -= 1
                if self.mode == "voice" and self.voice_ready and self.session_seq == seq:
                    self.pending_voice_text = (seq, formatted[:2000])
                    log.info("Queued agent reply for session_seq=%s: %s", seq, formatted[:120])
                else:
                    log.info("Agent reply dropped (session ended or superseded): %s", formatted[:120])

        threading.Thread(target=_worker, daemon=True).start()
        return True

    def mark_voice_ended(self, reason: str = "ended") -> None:
        """Mark voice call ended while keeping the browser chat tab alive."""
        should_sleep_chime = False
        with self._lock:
            self.last_activity_at = time.monotonic()
            if self.mode == "voice":
                self.mode = "idle"
                self.pending_voice_text = None
                self.voice_ready = False
                self.chime_played = False
                should_sleep_chime = reason in ("idle_timeout", "phrase_hangup")
        log.info("Voice call ended (%s); keeping browser tab alive for quick resume", reason)

        def _restore_and_chime() -> None:
            self.restore_station_volume(f"voice_ended:{reason}")
            if should_sleep_chime:
                play_chime_to_station(
                    self.cfg.bt_sink,
                    self.cfg.sleep_chime_wav_path,
                    self.cfg.chime_volume_percent,
                    is_sleep=True,
                )

        threading.Thread(target=_restore_and_chime, daemon=True).start()


def _alice_response(text: str, end_session: bool = True) -> dict[str, Any]:
    return {
        "response": {
            "text": text,
            "end_session": end_session,
        },
        "version": "1.0",
    }


def make_handler(
    manager: SessionManager,
    auth_store: SmartHomeAuthStore | None = None,
) -> type[BaseHTTPRequestHandler]:
    """Bind SessionManager and SmartHomeAuthStore to HTTP request handler class."""
    store = auth_store or SmartHomeAuthStore(manager.cfg.smarthome_auth_file)

    class BridgeHandler(BaseHTTPRequestHandler):
        server_version = "AliceGPTBridge/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:
            log.info("%s - %s", self.client_address[0], fmt % args)

        def _send_json(
            self,
            payload: dict[str, Any],
            status: int = HTTPStatus.OK,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, body: bytes, status: int = HTTPStatus.OK) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_raw(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return b""
            return self.rfile.read(length)

        def _read_json(self) -> dict[str, Any]:
            raw = self._read_raw()
            if not raw:
                return {}
            return json.loads(raw.decode("utf-8"))

        def _is_local_direct(self) -> bool:
            """Allow sensitive control routes only for direct localhost calls, not Funnel proxy."""
            return not (
                self.headers.get("X-Forwarded-For")
                or self.headers.get("X-Forwarded-Host")
                or self.headers.get("Forwarded")
            )

        def do_OPTIONS(self) -> None:
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, HEAD, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Request-Id")
            self.end_headers()

        def do_HEAD(self) -> None:
            sm_path = strip_smarthome_prefix(self.path)
            if sm_path in ("/v1.0", "/v1.0/"):
                self.send_response(HTTPStatus.OK)
                self.end_headers()
                return
            self.send_response(HTTPStatus.NOT_FOUND)
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            pure = parsed.path

            if pure == "/health":
                if self._is_local_direct():
                    self._send_json(manager.snapshot())
                else:
                    self._send_json({"ok": True})
                return
            if pure == "/session-state" and self._is_local_direct():
                self._send_json(manager.snapshot())
                return
            if pure == "/oauth/authorize":
                qs = parse_qs(parsed.query)
                client_id = (qs.get("client_id") or [""])[0]
                redirect_uri = (qs.get("redirect_uri") or [""])[0]
                state = (qs.get("state") or [""])[0]
                if client_id != store.client_id or not store.is_valid_redirect(redirect_uri):
                    self._send_html(b"<h1>Invalid OAuth client_id or redirect_uri</h1>", HTTPStatus.BAD_REQUEST)
                    return
                self._send_html(
                    render_authorize_html(client_id=client_id, redirect_uri=redirect_uri, state=state)
                )
                return

            sm_path = strip_smarthome_prefix(pure)
            if sm_path in ("/v1.0", "/v1.0/"):
                self._send_json({"ok": True})
                return
            if sm_path == "/v1.0/user/devices":
                if not store.is_valid_bearer(self.headers.get("Authorization")):
                    self._send_json({"error": "unauthorized"}, HTTPStatus.UNAUTHORIZED)
                    return
                req_id = self.headers.get("X-Request-Id", "")
                self._send_json(devices_list_payload(req_id))
                return

            self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            pure = urlparse(self.path).path

            if pure == "/webhook":
                self._handle_alice_webhook()
                return
            if pure == "/oauth/authorize":
                self._handle_oauth_authorize_post()
                return
            if pure == "/oauth/token":
                self._handle_oauth_token_post()
                return

            sm_path = strip_smarthome_prefix(pure)
            if sm_path.startswith("/v1.0/"):
                self._handle_smarthome_post(sm_path)
                return

            if not self._is_local_direct():
                self._send_json({"error": "forbidden"}, HTTPStatus.FORBIDDEN)
                return
            if pure == "/voice-ready":
                data = self._read_json()
                if data.get("diag"):
                    log.info("VOICE_READY diag: %s", json.dumps(data.get("diag"), ensure_ascii=False))
                accepted = manager.mark_voice_ready(data.get("url"))
                self._send_json({"ok": accepted})
                return
            if pure == "/chat-url":
                data = self._read_json()
                saved = manager.update_chat_url(data.get("url"))
                self._send_json({"ok": True, "chat_url": saved})
                return
            if pure == "/chat-rotated":
                manager.mark_rotated()
                self._send_json({"ok": True})
                return
            if pure == "/voice-ended":
                data = self._read_json()
                manager.mark_voice_ended(str(data.get("reason", "ended")))
                self._send_json({"ok": True})
                return
            if pure == "/media-action":
                data = self._read_json()
                with manager._lock:
                    manager.last_activity_at = time.monotonic()
                result = run_media_action(str(data.get("action", "")), manager.cfg)
                self._send_json(result)
                return
            if pure == "/agent-task":
                data = self._read_json()
                task = data.get("task") if isinstance(data, dict) else None
                if not isinstance(task, str) or not task.strip():
                    self._send_json({"ok": False, "error": "empty task"}, HTTPStatus.BAD_REQUEST)
                    return
                if not manager.submit_agent_task_async(task.strip()[:1000], data.get("session_seq")):
                    self._send_json({"ok": False, "error": "voice session is not active"}, HTTPStatus.CONFLICT)
                    return
                self._send_json({"ok": True, "status": "accepted"}, HTTPStatus.ACCEPTED)
                return
            if pure == "/voice-error":
                data = self._read_json()
                manager.report_voice_error(str(data.get("error", "unknown")))
                self._send_json({"ok": True})
                return
            if pure == "/diag":
                data = self._read_json()
                log.info("DIAG from extension: %s", json.dumps(data, ensure_ascii=False))
                self._send_json({"ok": True})
                return
            if pure == "/debug/start":
                manager.start_voice_async()
                self._send_json({"ok": True, "status": "starting"})
                return
            if pure == "/voice-text":
                if self.headers.get("Origin") or self.headers.get("Sec-Fetch-Site"):
                    self._send_json({"ok": False}, HTTPStatus.FORBIDDEN)
                    return
                try:
                    data = self._read_json()
                except (ValueError, UnicodeError):
                    data = None
                text = data.get("text") if isinstance(data, dict) else None
                if not isinstance(text, str) or not text.strip() or len(text) > 2000:
                    self._send_json({"ok": False, "error": "expected 1–2000 characters"}, HTTPStatus.BAD_REQUEST)
                    return
                with manager._lock:
                    if manager.mode != "voice" or not manager.voice_ready:
                        error = "voice is not ready"
                    elif manager.pending_voice_text and manager.pending_voice_text[0] == manager.session_seq:
                        error = "voice text is already queued"
                    else:
                        manager.pending_voice_text = (manager.session_seq, text.strip())
                        error = None
                if error:
                    self._send_json({"ok": False, "error": error}, HTTPStatus.CONFLICT)
                else:
                    self._send_json({"ok": True, "status": "queued"}, HTTPStatus.ACCEPTED)
                return
            if pure == "/voice-text/claim":
                if self.headers.get("X-Alice-Extension") != "voice-text":
                    self._send_json({"ok": False}, HTTPStatus.FORBIDDEN)
                    return
                data = self._read_json()
                text = None
                with manager._lock:
                    pending = manager.pending_voice_text
                    if (pending and manager.mode == "voice" and manager.voice_ready
                            and pending[0] == manager.session_seq == data.get("session_seq")):
                        text = pending[1]
                        manager.pending_voice_text = None
                self._send_json({"ok": True, "text": text})
                return
            if pure == "/debug/stop":
                manager.stop_voice_async()
                self._send_json({"ok": True, "status": "stopping"})
                return
            self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

        def _handle_oauth_authorize_post(self) -> None:
            form = parse_form_body(self._read_raw())
            client_id = (form.get("client_id") or [""])[0]
            redirect_uri = (form.get("redirect_uri") or [""])[0]
            state = (form.get("state") or [""])[0]
            pin = (form.get("pin") or [""])[0]

            code = store.create_code(client_id, redirect_uri, pin)
            if not code:
                self._send_html(
                    render_authorize_html(
                        client_id=client_id,
                        redirect_uri=redirect_uri,
                        state=state,
                        error="Неверный PIN или параметры клиента",
                    ),
                    HTTPStatus.UNAUTHORIZED,
                )
                return

            target = build_redirect_url(redirect_uri, code, state)
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", target)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def _handle_oauth_token_post(self) -> None:
            form = parse_form_body(self._read_raw())
            client_id, client_secret = extract_client_credentials(self.headers, form)
            grant_type = (form.get("grant_type") or [""])[0]

            if grant_type == "authorization_code":
                code = (form.get("code") or [""])[0]
                redirect_uri = (form.get("redirect_uri") or [""])[0]
                token_data = store.exchange_code(client_id, client_secret, code, redirect_uri)
            elif grant_type == "refresh_token":
                refresh_tok = (form.get("refresh_token") or [""])[0]
                token_data = store.refresh(client_id, client_secret, refresh_tok)
            else:
                log.warning("OAuth token unsupported grant_type=%s", grant_type)
                self._send_json({"error": "unsupported_grant_type"}, HTTPStatus.BAD_REQUEST)
                return

            if not token_data:
                log.warning("OAuth token rejected for grant_type=%s", grant_type)
                self._send_json({"error": "invalid_grant"}, HTTPStatus.UNAUTHORIZED)
                return

            log.info("OAuth token issued for grant_type=%s", grant_type)
            self._send_json(token_data, HTTPStatus.OK, extra_headers={"Cache-Control": "no-store"})

        def _handle_smarthome_post(self, sm_path: str) -> None:
            auth_header = self.headers.get("Authorization")
            if not store.is_valid_bearer(auth_header):
                self._send_json({"error": "unauthorized"}, HTTPStatus.UNAUTHORIZED)
                return

            req_id = self.headers.get("X-Request-Id", "")
            if sm_path == "/v1.0/user/unlink":
                store.revoke_bearer(auth_header)
                self._send_json({"request_id": req_id})
                return

            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "invalid json"}, HTTPStatus.BAD_REQUEST)
                return

            if sm_path == "/v1.0/user/devices/query":
                with manager._lock:
                    is_on = manager.mode in ("starting", "voice")
                self._send_json(devices_query_payload(req_id, is_on))
                return

            if sm_path == "/v1.0/user/devices/action":
                self._send_json(handle_devices_action(req_id, body, manager))
                return

            self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

        def _handle_alice_webhook(self) -> None:
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "invalid json"}, HTTPStatus.BAD_REQUEST)
                return

            session = body.get("session", {})
            req = body.get("request", {})

            if manager.cfg.allowed_skill_id and session.get("skill_id") != manager.cfg.allowed_skill_id:
                self._send_json(_alice_response("Доступ запрещён."), HTTPStatus.FORBIDDEN)
                return

            user_id = session.get("user", {}).get("user_id") or session.get("user_id")
            if manager.cfg.allowed_user_ids and user_id not in manager.cfg.allowed_user_ids:
                self._send_json(_alice_response("Неизвестный пользователь."), HTTPStatus.FORBIDDEN)
                return

            utterance = (req.get("command") or req.get("original_utterance") or "").strip().lower()

            # Health-check ping sent by Yandex Dialogs developer console
            if utterance == "ping":
                self._send_json(_alice_response("понг", end_session=True))
                return

            if any(word in utterance for word in manager.cfg.stop_keywords):
                manager.stop_voice_async()
                self._send_json(_alice_response("Отключаю чат.", end_session=True))
                return

            manager.start_voice_async()
            self._send_json(_alice_response("Включаю, подождите 10 секунд.", end_session=True))

    return BridgeHandler


def run_server(cfg: BridgeConfig | None = None) -> None:
    """Start blocking HTTP bridge server."""
    cfg = cfg or load_config()
    manager = SessionManager(cfg)
    server = ThreadingHTTPServer((cfg.host, cfg.port), make_handler(manager))

    def _on_sigterm(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _on_sigterm)
    log.info("Alice-ChatGPT Bridge listening on http://%s:%s", cfg.host, cfg.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Shutting down server...")
    finally:
        manager.restore_station_volume("server_shutdown")
        server.server_close()
