"""Yandex Smart Home API v1.0 and OAuth 2.0 provider for virtual switch 'AliceGPT'."""

from __future__ import annotations

import base64
import hmac
import html
import json
import logging
import secrets
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

log = logging.getLogger("alice_gpt.smarthome")

DEVICE_ID = "alicegpt-switch"
USER_ID = "alicegpt-local"
ALLOWED_REDIRECT_PREFIXES = (
    "https://social.yandex.net/broker/redirect",
    "https://dialogs.yandex.ru/",
)
CODE_TTL_SEC = 600


class SmartHomeAuthStore:
    """Persistent store for OAuth2 client credentials, PIN, codes, and bearer tokens."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._codes: dict[str, dict[str, Any]] = {}
        self.client_id: str = ""
        self.client_secret: str = ""
        self.pin: str = ""
        self.tokens: dict[str, dict[str, Any]] = {}
        self.refresh_tokens: dict[str, str] = {}
        self._load_or_init()

    def _load_or_init(self) -> None:
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                self.client_id = str(data.get("client_id") or "")
                self.client_secret = str(data.get("client_secret") or "")
                self.pin = str(data.get("pin") or "")
                self.tokens = dict(data.get("tokens") or {})
                self.refresh_tokens = dict(data.get("refresh_tokens") or {})
            except (OSError, json.JSONDecodeError) as exc:
                log.warning("Failed to load %s, regenerating: %s", self.path, exc)

        changed = False
        if not self.client_id:
            self.client_id = f"alicegpt-{secrets.token_hex(6)}"
            changed = True
        if not self.client_secret:
            self.client_secret = secrets.token_urlsafe(24)
            changed = True
        if not self.pin:
            self.pin = f"{secrets.randbelow(900000) + 100000}"
            changed = True

        if changed or not self.path.exists():
            self._save_locked()

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        payload = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "pin": self.pin,
            "tokens": self.tokens,
            "refresh_tokens": self.refresh_tokens,
        }
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(self.path)

    def is_valid_redirect(self, redirect_uri: str) -> bool:
        return any(redirect_uri.startswith(prefix) for prefix in ALLOWED_REDIRECT_PREFIXES)

    def create_code(self, client_id: str, redirect_uri: str, pin: str) -> str | None:
        with self._lock:
            if not hmac.compare_digest(client_id, self.client_id):
                return None
            if not hmac.compare_digest(pin.strip(), self.pin):
                return None
            if not self.is_valid_redirect(redirect_uri):
                return None
            # Clean expired codes
            now = time.time()
            self._codes = {k: v for k, v in self._codes.items() if v["exp"] > now}
            code = secrets.token_urlsafe(24)
            self._codes[code] = {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "exp": now + CODE_TTL_SEC,
            }
            return code

    def exchange_code(self, client_id: str, client_secret: str, code: str, redirect_uri: str) -> dict[str, Any] | None:
        with self._lock:
            if not (
                hmac.compare_digest(client_id, self.client_id)
                and hmac.compare_digest(client_secret, self.client_secret)
            ):
                log.warning("OAuth exchange rejected: client credentials mismatch")
                return None
            entry = self._codes.get(code)
            now = time.time()
            if not entry or entry["exp"] < now:
                self._codes.pop(code, None)
                log.warning("OAuth exchange rejected: unknown or expired code")
                return None
            if redirect_uri and entry["redirect_uri"] != redirect_uri:
                log.warning("OAuth exchange rejected: redirect_uri mismatch")
                return None
            # Allow idempotent broker retries within 20s if first 200 response timed out over WAN
            if "issued_pair" in entry:
                return entry["issued_pair"]
            pair = self._issue_token_pair_locked()
            entry["issued_pair"] = pair
            entry["exp"] = min(entry["exp"], now + 20)
            return pair

    def refresh(self, client_id: str, client_secret: str, refresh_token: str) -> dict[str, Any] | None:
        with self._lock:
            if not (
                hmac.compare_digest(client_id, self.client_id)
                and hmac.compare_digest(client_secret, self.client_secret)
            ):
                return None
            old_access = self.refresh_tokens.pop(refresh_token, None)
            if not old_access:
                return None
            self.tokens.pop(old_access, None)
            return self._issue_token_pair_locked()

    def _issue_token_pair_locked(self) -> dict[str, Any]:
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        self.tokens[access] = {"created_at": int(time.time()), "user_id": USER_ID}
        self.refresh_tokens[refresh] = access
        self._save_locked()
        return {
            "access_token": access,
            "refresh_token": refresh,
            "token_type": "bearer",
            "expires_in": 31536000,
        }

    def is_valid_bearer(self, auth_header: str | None) -> bool:
        if not auth_header or not auth_header.lower().startswith("bearer "):
            return False
        token = auth_header.split(" ", 1)[1].strip()
        with self._lock:
            return token in self.tokens

    def revoke_bearer(self, auth_header: str | None) -> None:
        if not auth_header or not auth_header.lower().startswith("bearer "):
            return
        token = auth_header.split(" ", 1)[1].strip()
        with self._lock:
            self.tokens.pop(token, None)
            for r_tok, a_tok in list(self.refresh_tokens.items()):
                if a_tok == token:
                    self.refresh_tokens.pop(r_tok, None)
            self._save_locked()


def extract_client_credentials(headers: Any, form: dict[str, list[str]]) -> tuple[str, str]:
    """Read client_id/client_secret from HTTP Basic auth or form body."""
    auth = headers.get("Authorization") or ""
    if auth.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(auth.split(" ", 1)[1].strip()).decode("utf-8")
            if ":" in decoded:
                cid, csec = decoded.split(":", 1)
                return cid, csec
        except Exception:
            pass
    cid = (form.get("client_id") or [""])[0]
    csec = (form.get("client_secret") or [""])[0]
    return cid, csec


def render_authorize_html(
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
    error: str = "",
) -> bytes:
    err_html = f'<p style="color:#ff6b6b;margin:0 0 12px">{html.escape(error)}</p>' if error else ""
    page = f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Связка AliceGPT — Умный дом</title>
<style>
  body{{font-family:system-ui,sans-serif;background:#111318;color:#f3f4f6;display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0;padding:16px}}
  .card{{background:#1c2029;border:1px solid #2e3440;border-radius:14px;padding:24px;max-width:360px;width:100%}}
  h1{{font-size:19px;margin:0 0 8px}}
  p{{font-size:14px;color:#9ca3af;margin:0 0 16px}}
  input{{width:100%;box-sizing:border-box;padding:12px;border-radius:10px;border:1px solid #374151;background:#0f1116;color:#fff;font-size:16px;margin-bottom:12px}}
  button{{width:100%;padding:12px;border:0;border-radius:10px;background:#6366f1;color:#fff;font-size:16px;font-weight:600;cursor:pointer}}
</style>
</head>
<body>
  <form class="card" method="POST" action="/oauth/authorize">
    <h1>Связка AliceGPT ↔ Умный дом</h1>
    <p>Введи 6-значный PIN из терминала или файла smarthome_auth.json</p>
    {err_html}
    <input type="hidden" name="client_id" value="{html.escape(client_id)}">
    <input type="hidden" name="redirect_uri" value="{html.escape(redirect_uri)}">
    <input type="hidden" name="state" value="{html.escape(state)}">
    <input type="password" name="pin" inputmode="numeric" placeholder="PIN-код" required autofocus>
    <button type="submit">Подключить AliceGPT</button>
  </form>
</body>
</html>"""
    return page.encode("utf-8")


def build_redirect_url(redirect_uri: str, code: str, state: str) -> str:
    sep = "&" if "?" in redirect_uri else "?"
    params = {"code": code}
    if state:
        params["state"] = state
    return f"{redirect_uri}{sep}{urlencode(params)}"


def strip_smarthome_prefix(path: str) -> str:
    """Normalize both /smarthome/v1.0/... and /v1.0/... to /v1.0/..."""
    pure = urlparse(path).path
    if pure.startswith("/smarthome/"):
        return pure[len("/smarthome"):]
    if pure == "/smarthome":
        return "/"
    return pure


def devices_list_payload(request_id: str) -> dict[str, Any]:
    return {
        "request_id": request_id,
        "payload": {
            "user_id": USER_ID,
            "devices": [
                {
                    "id": DEVICE_ID,
                    "name": "AliceGPT",
                    "description": "Голосовой режим ChatGPT на ноутбуке",
                    "type": "devices.types.switch",
                    "capabilities": [
                        {
                            "type": "devices.capabilities.on_off",
                            "retrievable": True,
                            "reportable": False,
                        }
                    ],
                }
            ],
        },
    }


def devices_query_payload(request_id: str, is_on: bool) -> dict[str, Any]:
    return {
        "request_id": request_id,
        "payload": {
            "devices": [
                {
                    "id": DEVICE_ID,
                    "capabilities": [
                        {
                            "type": "devices.capabilities.on_off",
                            "state": {
                                "instance": "on",
                                "value": bool(is_on),
                            },
                        }
                    ],
                }
            ]
        },
    }


def handle_devices_action(request_id: str, body: dict[str, Any], manager: Any) -> dict[str, Any]:
    """Process Yandex Smart Home action request for virtual switch 'AliceGPT'."""
    req_devices = body.get("payload", {}).get("devices", [])
    resp_devices: list[dict[str, Any]] = []

    for dev in req_devices:
        dev_id = dev.get("id")
        caps_out: list[dict[str, Any]] = []
        for cap in dev.get("capabilities", []):
            cap_type = cap.get("type")
            state = cap.get("state") or {}
            instance = state.get("instance")
            if dev_id == DEVICE_ID and cap_type == "devices.capabilities.on_off" and instance == "on":
                turn_on = bool(state.get("value"))
                if turn_on:
                    manager.start_voice_async()
                else:
                    manager.stop_voice_async()
                caps_out.append(
                    {
                        "type": cap_type,
                        "state": {
                            "instance": "on",
                            "action_result": {"status": "DONE"},
                        },
                    }
                )
            else:
                caps_out.append(
                    {
                        "type": cap_type,
                        "state": {
                            "instance": instance,
                            "action_result": {
                                "status": "ERROR",
                                "error_code": "INVALID_ACTION",
                            },
                        },
                    }
                )
        resp_devices.append({"id": dev_id, "capabilities": caps_out})

    return {
        "request_id": request_id,
        "payload": {"devices": resp_devices},
    }


def parse_form_body(raw_bytes: bytes) -> dict[str, list[str]]:
    return parse_qs(raw_bytes.decode("utf-8", errors="replace"), keep_blank_values=True)
