"""Bridge between AliceGPT HTTP server and a dedicated Antigravity Flash session."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path

log = logging.getLogger("alice_gpt.agent")

AGENTAPI_PATH = Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi"
APP_DATA_DIR = Path.home() / ".gemini" / "antigravity"
DAEMON_DIR = APP_DATA_DIR / "daemon"
BRAIN_DIR = APP_DATA_DIR / "brain"

DEFAULT_MODEL = "gemini-3.8-flash-medium"
REMIND_EVERY_N_TASKS = 10
AGENT_RULES_PATH = Path(__file__).resolve().parent / "AGENT_RULES.md"
VOICE_RESULT_RE = re.compile(r"<VOICE_RESULT>(.*?)</VOICE_RESULT>", re.DOTALL | re.IGNORECASE)

BOOTSTRAP_PROMPT = (
    f"Прочитай правила в {AGENT_RULES_PATH} и работай строго по ним. "
    "Подтверди готовность ответом: <VOICE_RESULT>Воркер готов.</VOICE_RESULT>"
)


def _discover_ls_env() -> dict[str, str]:
    """Build environment with live Antigravity language-server address and CSRF token."""
    env = os.environ.copy()
    env.pop("ANTIGRAVITY_PROJECT_ID", None)
    env.setdefault("ANTIGRAVITY_APP_DATA_DIR", str(APP_DATA_DIR))

    if DAEMON_DIR.exists():
        hubs = sorted(DAEMON_DIR.glob("hub_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for hf in hubs:
            try:
                data = json.loads(hf.read_text(encoding="utf-8"))
                pid = int(data.get("pid") or 0)
                port = int(data.get("httpPort") or 0)
                tok = data.get("csrfToken") or ""
                if pid > 0 and port > 0 and tok:
                    os.kill(pid, 0)
                    env["ANTIGRAVITY_LS_ADDRESS"] = f"127.0.0.1:{port}"
                    env["ANTIGRAVITY_CSRF_TOKEN"] = tok
                    return env
            except (OSError, ValueError, json.JSONDecodeError):
                continue
    return env


def _transcript_path(conv_id: str, full: bool = False) -> Path:
    name = "transcript_full.jsonl" if full else "transcript.jsonl"
    return BRAIN_DIR / conv_id / ".system_generated" / "logs" / name


def _count_lines(path: Path) -> int:
    if not path.exists():
        return 0
    try:
        with path.open("r", encoding="utf-8") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


def _read_full_content(conv_id: str, line_idx: int, fallback: str) -> str:
    full_path = _transcript_path(conv_id, full=True)
    if not full_path.exists():
        return fallback
    try:
        with full_path.open("r", encoding="utf-8") as fh:
            for idx, raw in enumerate(fh):
                if idx == line_idx:
                    obj = json.loads(raw)
                    content = obj.get("content")
                    if isinstance(content, str) and content:
                        return content
                    break
    except (OSError, json.JSONDecodeError):
        pass
    return fallback


def _extract_voice_result(raw_text: str) -> str:
    match = VOICE_RESULT_RE.search(raw_text)
    text = match.group(1) if match else raw_text
    text = re.sub(r"[`*_#]+", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:1800]


class AntigravityWorker:
    """Manages a persistent Flash conversation via agentapi."""

    def __init__(self, state_file: Path, model_id: str = DEFAULT_MODEL) -> None:
        self.state_file = state_file
        self.model_id = model_id
        self._lock = threading.Lock()
        self.conv_id: str | None = None
        self.task_count: int = 0
        self._load_state()

    def _load_state(self) -> None:
        if not self.state_file.exists():
            return
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.conv_id = data.get("conversation_id") or None
            self.task_count = int(data.get("task_count") or 0)
        except (OSError, ValueError, json.JSONDecodeError):
            self.conv_id = None
            self.task_count = 0

    def _save_state(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {"conversation_id": self.conv_id, "task_count": self.task_count},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        tmp.replace(self.state_file)

    def _wait_reply(self, conv_id: str, start_line: int, timeout_sec: float = 45.0) -> str:
        tpath = _transcript_path(conv_id)
        deadline = time.monotonic() + timeout_sec
        processed = start_line

        while time.monotonic() < deadline:
            time.sleep(0.2)
            if not tpath.exists():
                continue
            try:
                lines = tpath.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue

            if len(lines) <= processed:
                continue

            new_lines = lines[processed:]
            base_idx = processed
            processed = len(lines)

            for offset, raw in enumerate(new_lines):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    ev = json.loads(raw)
                except json.JSONDecodeError:
                    continue

                if ev.get("type") == "PLANNER_RESPONSE" and ev.get("source") == "MODEL" and not ev.get("tool_calls"):
                    content = ev.get("content")
                    if isinstance(content, str) and content.strip():
                        if "truncated_fields" in ev or "<truncated" in content:
                            content = _read_full_content(conv_id, base_idx + offset, content)
                        return _extract_voice_result(content)

        raise TimeoutError("Timed out waiting for Antigravity Flash response")

    def _start_new_conversation(self) -> str:
        env = _discover_ls_env()
        res = subprocess.run(
            [
                str(AGENTAPI_PATH),
                "new-conversation",
                f"--model={self.model_id}",
                "--title=AliceGPT Voice Worker",
                BOOTSTRAP_PROMPT,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"agentapi new-conversation failed: {res.stderr.strip() or res.stdout.strip()}")

        data = json.loads(res.stdout)
        if data.get("error"):
            raise RuntimeError(f"agentapi error: {data['error']}")
        conv_id = data["response"]["newConversation"]["conversationId"]
        self.conv_id = conv_id
        self.task_count = 0
        self._save_state()
        log.info("Started new Antigravity Flash worker session: %s", conv_id)

        # Wait briefly for bootstrap ack so the next send-message doesn't collide
        try:
            self._wait_reply(conv_id, 0, timeout_sec=20.0)
        except TimeoutError:
            log.warning("Bootstrap reply timed out for %s, continuing anyway", conv_id)
        return conv_id

    def _send_message(self, conv_id: str, prompt: str) -> None:
        env = _discover_ls_env()
        res = subprocess.run(
            [str(AGENTAPI_PATH), "send-message", conv_id, prompt],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"agentapi send-message failed: {res.stderr.strip() or res.stdout.strip()}")

    def run_task(self, task_text: str, timeout_sec: float = 45.0) -> str:
        """Send a task to the Flash worker and return a voice-ready reply."""
        if not AGENTAPI_PATH.exists():
            raise RuntimeError("agentapi binary not found")

        with self._lock:
            if not self.conv_id:
                self._start_new_conversation()

            assert self.conv_id is not None
            conv_id = self.conv_id
            payload = task_text
            if self.task_count > 0 and self.task_count % REMIND_EVERY_N_TASKS == 0:
                payload = (
                    f"Если ты не помнишь содержание {AGENT_RULES_PATH}, прочитай его.\n"
                    f"{task_text}"
                )

            start_line = _count_lines(_transcript_path(conv_id))
            try:
                self._send_message(conv_id, payload)
            except RuntimeError as exc:
                log.warning("send-message failed (%s); recreating worker session", exc)
                conv_id = self._start_new_conversation()
                start_line = _count_lines(_transcript_path(conv_id))
                self._send_message(conv_id, task_text)

            self.task_count += 1
            self._save_state()
            return self._wait_reply(conv_id, start_line, timeout_sec=timeout_sec)
