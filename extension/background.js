const BRIDGE_BASE = "http://127.0.0.1:8765";

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg?.type === "GET_SESSION_STATE") {
    fetch(`${BRIDGE_BASE}/session-state`)
      .then((res) => res.json())
      .then((data) => sendResponse({ ok: true, data }))
      .catch((err) => sendResponse({ ok: false, error: String(err) }));
    return true;
  }

  if (msg?.type === "CLAIM_VOICE_TEXT") {
    fetch(`${BRIDGE_BASE}/voice-text/claim`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Alice-Extension": "voice-text" },
      body: JSON.stringify({ session_seq: msg.sessionSeq }),
    })
      .then((res) => res.json())
      .then(sendResponse)
      .catch(() => sendResponse({ ok: false }));
    return true;
  }

  if (msg?.type === "VOICE_READY") {
    fetch(`${BRIDGE_BASE}/voice-ready`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url: msg.url || "", diag: msg.diag || null }),
    })
      .then((res) => res.json())
      .then((data) => sendResponse({ ok: true, data }))
      .catch((err) => sendResponse({ ok: false, error: String(err) }));
    return true;
  }

  if (msg?.type === "CHAT_URL") {
    fetch(`${BRIDGE_BASE}/chat-url`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url: msg.url || "" }),
    })
      .then((res) => res.json())
      .then((data) => sendResponse({ ok: true, data }))
      .catch((err) => sendResponse({ ok: false, error: String(err) }));
    return true;
  }

  if (msg?.type === "CHAT_ROTATED") {
    fetch(`${BRIDGE_BASE}/chat-rotated`, { method: "POST" })
      .then((res) => res.json())
      .then((data) => sendResponse({ ok: true, data }))
      .catch((err) => sendResponse({ ok: false, error: String(err) }));
    return true;
  }

  if (msg?.type === "VOICE_ENDED") {
    fetch(`${BRIDGE_BASE}/voice-ended`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reason: msg.reason || "ended" }),
    })
      .then((res) => res.json())
      .then((data) => sendResponse({ ok: true, data }))
      .catch((err) => sendResponse({ ok: false, error: String(err) }));
    return true;
  }

  if (msg?.type === "MEDIA_ACTION") {
    fetch(`${BRIDGE_BASE}/media-action`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: msg.action || "" }),
    })
      .then((res) => res.json())
      .then((data) => sendResponse({ ok: true, data }))
      .catch((err) => sendResponse({ ok: false, error: String(err) }));
    return true;
  }

  if (msg?.type === "AGENT_TASK") {
    fetch(`${BRIDGE_BASE}/agent-task`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ task: msg.task, session_seq: msg.sessionSeq }),
    })
      .then(async (res) => {
        const data = await res.json();
        sendResponse({ ok: res.ok && data.ok === true, error: data.error, workerVersion: chrome.runtime.getManifest().version });
      })
      .catch((err) => sendResponse({ ok: false, error: String(err), workerVersion: chrome.runtime.getManifest().version }));
    return true;
  }

  if (msg?.type === "VOICE_ERROR") {
    fetch(`${BRIDGE_BASE}/voice-error`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ error: msg.error || "unknown" }),
    })
      .then(() => sendResponse({ ok: true }))
      .catch(() => sendResponse({ ok: false }));
    return true;
  }

  if (msg?.type === "DIAG") {
    fetch(`${BRIDGE_BASE}/diag`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...msg.payload, workerVersion: chrome.runtime.getManifest().version }),
    })
      .then(() => sendResponse({ ok: true }))
      .catch(() => sendResponse({ ok: false }));
    return true;
  }

  return false;
});
