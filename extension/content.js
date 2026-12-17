(() => {
  const LOOP_POLL_MS = 650;
  const FAST_POLL_MS = 350;
  const FIND_BUTTON_TIMEOUT_MS = 18000;
  const VOICE_CONNECT_TIMEOUT_MS = 15000;
  const END_CONFIRM_POLLS = 4;
  const MEDIA_COOLDOWN_MS = 3500;
  const END_BUTTON_GRACE_MS = 1500;

  const HANGUP_PHRASES = ["кладу трубку"];
  const CHECK_PC_PHRASES = ["проверяю компьютер"];
  const AGENT_DEBOUNCE_MS = 1200;
  const pendingAgentTimers = new WeakMap();
  const ECHO_TEST_REPLY = "Это текстовое сообщение от моста. Скажи вслух: «Текст получен, маяк семь».";
  const ECHO_TEST_PHRASES = ["проверка тест", "проверка эхо"];

  const MEDIA_COMMANDS = [
    { phrase: "ставлю паузу", action: "pause" },
    { phrase: "убираю паузу", action: "play" },
    { phrase: "переключаю вперед", action: "next" },
    { phrase: "переключаю назад", action: "previous" },
  ];

  const firedNodeActions = new WeakMap();
  const seenNodeText = new WeakMap();
  const firedTranscriptActions = new Map();
  const lastDomTextById = new Map();
  const baselineNodes = new WeakSet();
  const baselineMessageIds = new Set();
  const lastActionAt = new Map();

  function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  function sendBg(msg) {
    return new Promise((resolve) => {
      let settled = false;
      const timer = setTimeout(() => {
        if (!settled) {
          settled = true;
          resolve({ ok: false, error: "sendMessage timeout" });
        }
      }, 3000);
      try {
        chrome.runtime.sendMessage(msg, (resp) => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          if (chrome.runtime.lastError) {
            resolve({ ok: false, error: chrome.runtime.lastError.message });
            return;
          }
          resolve(resp || { ok: false });
        });
      } catch (err) {
        if (!settled) {
          settled = true;
          clearTimeout(timer);
          resolve({ ok: false, error: String(err) });
        }
      }
    });
  }

  function isVisible(el) {
    if (!el) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 && !el.disabled;
  }

  function findVoiceButton() {
    const testIdBtn = document.querySelector('button[data-testid="composer-speech-button"]');
    if (isVisible(testIdBtn)) return testIdBtn;

    const buttons = Array.from(document.querySelectorAll("button"));
    for (const btn of buttons) {
      if (!isVisible(btn)) continue;
      const label = (btn.getAttribute("aria-label") || btn.title || "").toLowerCase();
      if (!label) continue;
      if (
        label.includes("dictat") ||
        label.includes("диктов") ||
        label.includes("end") ||
        label.includes("stop") ||
        label.includes("exit") ||
        label.includes("close") ||
        label.includes("mute") ||
        label.includes("setting") ||
        label.includes("sidebar") ||
        label.includes("заверш") ||
        label.includes("законч") ||
        label.includes("отмен") ||
        label.includes("настрой") ||
        label.includes("панел") ||
        label.includes("боков")
      ) {
        continue;
      }
      if (
        label.includes("voice") ||
        label.includes("голос") ||
        label.includes("речь") ||
        label.includes("live")
      ) {
        return btn;
      }
    }
    return null;
  }

  function findEndCallButton() {
    const testIds = [
      'button[data-testid="close-voice-mode-button"]',
      'button[data-testid="stop-voice-mode-button"]',
    ];
    for (const sel of testIds) {
      const el = document.querySelector(sel);
      if (isVisible(el)) return el;
    }

    const buttons = Array.from(document.querySelectorAll("button"));
    for (const btn of buttons) {
      if (!isVisible(btn)) continue;
      const aria = (btn.getAttribute("aria-label") || btn.title || "").toLowerCase();
      const text = (btn.textContent || "").trim().toLowerCase();
      const label = aria || (text.length <= 28 ? text : "");
      if (!label) continue;
      if (
        label.includes("mute") ||
        label.includes("sidebar") ||
        label.includes("панел") ||
        label.includes("боков") ||
        label.includes("настрой") ||
        label.includes("setting") ||
        label.includes("субтитр") ||
        label.includes("caption") ||
        label.includes("отправ") ||
        label.includes("send")
      ) {
        continue;
      }
      if (
        label.includes("end voice") ||
        label.includes("end call") ||
        label.includes("exit voice") ||
        label.includes("stop voice") ||
        label === "end" ||
        label.includes("завершить") ||
        label.includes("закончить")
      ) {
        return btn;
      }
    }
    return null;
  }

  function looksLoggedOut() {
    const buttons = Array.from(document.querySelectorAll("button, a"));
    return buttons.some((el) => {
      if (!isVisible(el)) return false;
      const text = (el.textContent || "").trim().toLowerCase();
      return text === "log in" || text === "войти";
    });
  }

  function collectButtonInfo(btn) {
    if (!btn) return null;
    return {
      testid: btn.getAttribute("data-testid") || "",
      aria: btn.getAttribute("aria-label") || "",
      title: btn.title || "",
      text: (btn.textContent || "").trim().slice(0, 40),
    };
  }

  function findStrictComposerSpeechButton() {
    const btn = document.querySelector('button[data-testid="composer-speech-button"]');
    return isVisible(btn) ? btn : null;
  }

  function findVisibleMuteButton() {
    const muteSelectors = [
      'button[aria-label*="mute" i]',
      'button[aria-label*="выключить микрофон" i]',
      'button[aria-label*="включить микрофон" i]',
      'button[aria-label*="отключить микрофон" i]',
    ];
    for (const sel of muteSelectors) {
      const el = document.querySelector(sel);
      if (isVisible(el)) return el;
    }
    return null;
  }

  function findLargeCanvas() {
    const canvases = Array.from(document.querySelectorAll("canvas"));
    for (const c of canvases) {
      const r = c.getBoundingClientRect();
      if (r.width >= 80 && r.height >= 80) {
        return { w: Math.round(r.width), h: Math.round(r.height) };
      }
    }
    return null;
  }

  function buildDiagSnapshot(tag) {
    const endBtn = findEndCallButton();
    const muteBtn = findVisibleMuteButton();
    const canvasHit = findLargeCanvas();
    const composerBtn = findStrictComposerSpeechButton();
    const voiceBtn = findVoiceButton();
    const visibleButtons = Array.from(document.querySelectorAll("button"))
      .filter((b) => isVisible(b))
      .slice(0, 20)
      .map((b) => collectButtonInfo(b));

    return {
      tag,
      version: chrome.runtime.getManifest().version,
      url: location.href,
      composerBtn: Boolean(composerBtn),
      voiceBtn: collectButtonInfo(voiceBtn),
      endBtn: collectButtonInfo(endBtn),
      muteBtn: collectButtonInfo(muteBtn),
      canvasHit,
      rtcDataset: document.documentElement?.dataset?.aliceGptRtc || null,
      visibleButtons,
    };
  }

  function diagSnapshot(tag) {
    sendBg({ type: "DIAG", payload: buildDiagSnapshot(tag) });
  }

  function isVoiceSessionActive() {
    if (findEndCallButton() || findVisibleMuteButton()) return true;
    if (document.documentElement?.dataset?.aliceGptRtc === "1") return true;
    return !findStrictComposerSpeechButton() && Boolean(findLargeCanvas());
  }

  function isThreadUrl(url) {
    return /^https:\/\/(www\.)?chatgpt\.com\/c\/[A-Za-z0-9-]+/.test(url || "");
  }

  function normalizeText(text) {
    return (text || "")
      .toLowerCase()
      .replace(/ё/g, "е")
      .replace(/[^\p{L}\p{N}\s]/gu, " ")
      .replace(/\s+/g, " ")
      .trim();
  }

  function markExistingMessagesAsBaseline() {
    baselineMessageIds.clear();
    for (const node of document.querySelectorAll('[data-message-author-role="assistant"]')) {
      baselineNodes.add(node);
      const id = node.getAttribute("data-message-id");
      if (id) baselineMessageIds.add(id);
    }
  }

  function matchAndDispatchMedia(rawText, firedSet, endCall, submitAgentTask) {
    const padded = ` ${normalizeText(rawText)} `;
    if (padded.length <= 2) return;

    if (HANGUP_PHRASES.some((phrase) => padded.includes(` ${phrase} `))) {
      endCall("phrase_hangup");
      return true;
    }

    const now = Date.now();
    if (!firedSet.has("check_pc") && CHECK_PC_PHRASES.some((phrase) => padded.includes(` ${phrase} `))) {
      const prevTs = lastActionAt.get("check_pc") || 0;
      firedSet.add("check_pc");
      if (!prevTs || now - prevTs >= MEDIA_COOLDOWN_MS) {
        lastActionAt.set("check_pc", now);
        submitAgentTask("check_pc", "Проверь состояние компьютера: батарея, температура, загрузка CPU, RAM, топ процессов и сеть.");
      }
    }

    const norm = padded.trim();
    const agentTriggers = [
      { key: "agent_pass", prefix: "передаю агенту ", label: "" },
      { key: "yt_search", prefix: "ищу в youtube ", label: "Найди в YouTube: " },
    ];
    for (const { key, prefix, label } of agentTriggers) {
      if (firedSet.has(key)) continue;
      const idx = norm.indexOf(prefix);
      if (idx === -1) continue;
      const tail = norm.slice(idx + prefix.length).trim();
      if (!tail) continue;
      const prevTimer = pendingAgentTimers.get(firedSet);
      if (prevTimer) clearTimeout(prevTimer);
      pendingAgentTimers.set(
        firedSet,
        setTimeout(() => {
          pendingAgentTimers.delete(firedSet);
          if (firedSet.has(key)) return;
          const prevTs = lastActionAt.get(key) || 0;
          firedSet.add(key);
          if (!prevTs || Date.now() - prevTs >= MEDIA_COOLDOWN_MS) {
            lastActionAt.set(key, Date.now());
            submitAgentTask(key, `${label}${tail}`);
          }
        }, AGENT_DEBOUNCE_MS)
      );
      break;
    }

    if (!firedSet.has("echo_test") && ECHO_TEST_PHRASES.some((phrase) => padded.includes(` ${phrase} `))) {
      const prevTs = lastActionAt.get("echo_test") || 0;
      firedSet.add("echo_test");
      if (!prevTs || now - prevTs >= MEDIA_COOLDOWN_MS) {
        lastActionAt.set("echo_test", now);
        sendBg({
          type: "DIAG",
          payload: { tag: "echo_test_triggered", rawText: rawText.slice(0, 120) },
        });
        window.postMessage(
          {
            source: "alice-gpt-content",
            kind: "inject_text",
            text: ECHO_TEST_REPLY,
          },
          location.origin
        );
      }
    }

    for (const { phrase, action } of MEDIA_COMMANDS) {
      if (firedSet.has(action)) continue;
      if (!padded.includes(` ${phrase} `)) continue;

      const prevTs = lastActionAt.get(action) || 0;
      firedSet.add(action);
      if (prevTs && now - prevTs < MEDIA_COOLDOWN_MS) continue;

      lastActionAt.set(action, now);
      sendBg({ type: "MEDIA_ACTION", action });
    }
  }

  function scanAssistantMediaCommands(endCall, submitAgentTask) {
    const nodes = document.querySelectorAll('[data-message-author-role="assistant"]');
    if (!nodes.length) return false;

    let sawUpdate = false;
    for (const node of nodes) {
      const id = node.getAttribute("data-message-id");
      if (baselineNodes.has(node) || baselineMessageIds.has(id)) continue;
      const text = (node.innerText || node.textContent || "").trim();
      const previous = id ? lastDomTextById.get(id) : seenNodeText.get(node);
      if (!text || previous === text) continue;
      if (id) lastDomTextById.set(id, text);
      else seenNodeText.set(node, text);
      sawUpdate = true;
      let firedSet = firedNodeActions.get(node);
      if (!firedSet) {
        firedSet = new Set();
        firedNodeActions.set(node, firedSet);
      }
      if (matchAndDispatchMedia(text, firedSet, endCall, submitAgentTask)) break;
    }
    return sawUpdate;
  }

  async function startVoiceCall(hasBrowserAudio, isCurrent) {
    diagSnapshot("start_entry");
    if (hasBrowserAudio && isVoiceSessionActive()) {
      await sendBg({
        type: "VOICE_READY",
        url: location.href,
        diag: buildDiagSnapshot("already_active"),
      });
      return true;
    }

    // If a stale voice overlay is up with no actual audio stream, close it first
    if (!hasBrowserAudio && !findVoiceButton()) {
      const staleEndBtn = findEndCallButton();
      if (staleEndBtn) {
        staleEndBtn.click();
        await sleep(800);
      }
    }

    const findDeadline = Date.now() + FIND_BUTTON_TIMEOUT_MS;
    let voiceBtn = null;

    while (isCurrent() && Date.now() < findDeadline) {
      if (hasBrowserAudio && isVoiceSessionActive()) {
        await sendBg({
          type: "VOICE_READY",
          url: location.href,
          diag: buildDiagSnapshot("wait_btn_already_active"),
        });
        return true;
      }
      voiceBtn = findVoiceButton();
      if (voiceBtn) break;
      if (looksLoggedOut()) {
        diagSnapshot("logged_out");
        await sendBg({ type: "VOICE_ERROR", error: "ChatGPT session is not logged in" });
        return false;
      }
      await sleep(FAST_POLL_MS);
    }

    if (!isCurrent()) return false;
    if (!voiceBtn) {
      if (!hasBrowserAudio) {
        // Recover from wedged page UI on reused browser by reloading cleanly once
        diagSnapshot("btn_not_found_reload");
        location.reload();
        return false;
      }
      diagSnapshot("btn_not_found");
      await sendBg({ type: "VOICE_ERROR", error: "Voice Mode button not found on page" });
      return false;
    }

    voiceBtn.click();

    const connectDeadline = Date.now() + VOICE_CONNECT_TIMEOUT_MS;
    while (isCurrent() && Date.now() < connectDeadline) {
      if (isVoiceSessionActive()) {
        await sendBg({
          type: "VOICE_READY",
          url: location.href,
          diag: buildDiagSnapshot("after_click_ready"),
        });
        return true;
      }
      await sleep(FAST_POLL_MS);
    }

    if (!isCurrent()) return false;
    if (!findVoiceButton() && !looksLoggedOut()) {
      await sendBg({
        type: "VOICE_READY",
        url: location.href,
        diag: buildDiagSnapshot("after_click_fallback_ready"),
      });
      return true;
    }

    diagSnapshot("after_click_timeout");
    await sendBg({ type: "VOICE_ERROR", error: "Voice Mode UI did not activate after click" });
    return false;
  }

  async function watchLoop() {
    let lastHandledSeq = 0;
    let activeSeq = 0;
    let endingSeq = 0;
    let inactiveStreak = 0;
    let lastReportedUrl = "";
    let lastSpeechAt = performance.now();
    let idleTimeoutMs = 45000;
    let nextIdleDiagnosticAt = 0;
    let lastActivitySource = "start";

    let submitAgentTask = () => {};
    async function dispatchAgentTask(sessionSeq, key, task) {
      if (sessionSeq !== activeSeq) return;
      const result = await sendBg({ type: "AGENT_TASK", task, sessionSeq });
      sendBg({ type: "DIAG", payload: {
        tag: "agent_task_dispatch", key, accepted: result?.ok === true,
        error: result?.error, agentWorkerVersion: result?.workerVersion,
      } });
    }

    async function endCall(reason) {
      const seq = activeSeq;
      if (!seq || endingSeq === seq) return;
      endingSeq = seq;
      lastHandledSeq = seq;
      activeSeq = 0;

      const endBtn = reason === "ended" ? null : findEndCallButton();
      endBtn?.click();

      // Wait for the bridge to acknowledge the end before reloading the tab.
      let result = await sendBg({ type: "VOICE_ENDED", reason });
      for (let attempt = 0; attempt < 2 && !result?.data?.ok && lastHandledSeq === seq; attempt++) {
        await sleep(LOOP_POLL_MS);
        if (lastHandledSeq !== seq) return;
        result = await sendBg({ type: "VOICE_ENDED", reason });
      }
      if (reason === "ended") return;

      if (endBtn) await sleep(END_BUTTON_GRACE_MS);
      if (lastHandledSeq === seq && (!endBtn || isVoiceSessionActive())) {
        location.reload();
      }
    }

    window.addEventListener("message", (ev) => {
      if (ev.source !== window || ev.origin !== location.origin || ev.data?.source !== "alice-gpt-hook") return;
      if (ev.data.kind === "hook_diag") {
        sendBg({
          type: "DIAG",
          payload: { transport: ev.data.transport, eventType: ev.data.eventType },
        });
        return;
      }
      if (!activeSeq) return;
      if (ev.data.kind === "activity") {
        lastSpeechAt = performance.now();
        lastActivitySource = "webrtc";
        return;
      }
      if (ev.data.kind !== "transcript" || typeof ev.data.text !== "string") return;

      const key = String(ev.data.id || "default");
      let firedSet = firedTranscriptActions.get(key);
      if (!firedSet) {
        firedSet = new Set();
        firedTranscriptActions.set(key, firedSet);
        if (firedTranscriptActions.size > 100) {
          const oldest = firedTranscriptActions.keys().next().value;
          firedTranscriptActions.delete(oldest);
        }
      }
      matchAndDispatchMedia(ev.data.text, firedSet, endCall, submitAgentTask);
    });

    const observer = new MutationObserver(() => {
      if (activeSeq && scanAssistantMediaCommands(endCall, submitAgentTask)) {
        lastSpeechAt = performance.now();
        lastActivitySource = "assistant_dom";
      }
    });
    if (document.body) {
      observer.observe(document.body, { childList: true, subtree: true, characterData: true });
    }

    while (true) {
      const stateResp = await sendBg({ type: "GET_SESSION_STATE" });
      const data = stateResp?.data;

      if (typeof data?.idle_sleep_timeout_sec === "number") {
        idleTimeoutMs = Math.max(0, data.idle_sleep_timeout_sec * 1000);
      }

      if (data?.mode === "voice") {
        if (data.need_new_chat) {
          await sendBg({ type: "CHAT_ROTATED" });
          if (location.pathname !== "/") {
            window.location.replace("https://chatgpt.com/");
            return;
          }
        }

        const seq = Number(data.session_seq || 0);
        if (seq > lastHandledSeq) {
          activeSeq = seq;
          submitAgentTask = (key, task) => dispatchAgentTask(seq, key, task);
          inactiveStreak = 0;
          lastSpeechAt = performance.now();
          firedTranscriptActions.clear();
          lastDomTextById.clear();
          lastActionAt.clear();
          markExistingMessagesAsBaseline();
          const started = await startVoiceCall(Boolean(data.browser_has_audio), () => activeSeq === seq);
          if (endingSeq === seq) {
            await sleep(LOOP_POLL_MS);
            continue;
          }
          if (started || findVoiceButton() || isVoiceSessionActive()) {
            lastHandledSeq = seq;
          }
          if (!started && !isVoiceSessionActive()) activeSeq = 0;
          lastSpeechAt = performance.now();
          lastActivitySource = "start";
          nextIdleDiagnosticAt = lastSpeechAt + idleTimeoutMs;
        }

        if (activeSeq && data.voice_ready && data.voice_text_pending &&
            document.documentElement?.dataset?.aliceGptRtc === "1") {
          const result = await sendBg({ type: "CLAIM_VOICE_TEXT", sessionSeq: activeSeq });
          if (result?.ok && typeof result.text === "string") {
            window.postMessage({ source: "alice-gpt-content", kind: "inject_text", text: result.text }, location.origin);
          }
        }

        if (isThreadUrl(location.href) && location.href !== lastReportedUrl) {
          lastReportedUrl = location.href;
          await sendBg({ type: "CHAT_URL", url: location.href });
        }
      } else if (data?.mode === "idle") {
        lastHandledSeq = Math.max(lastHandledSeq, Number(data.session_seq || 0));
        activeSeq = 0;
      }

      if (activeSeq && scanAssistantMediaCommands(endCall, submitAgentTask)) {
        lastSpeechAt = performance.now();
        lastActivitySource = "assistant_dom";
      }

      if (activeSeq) {
        const now = performance.now();
        if (nextIdleDiagnosticAt && now >= nextIdleDiagnosticAt) {
          nextIdleDiagnosticAt = 0;
          sendBg({ type: "DIAG", payload: {
            tag: "idle_watch", silentMs: Math.round(now - lastSpeechAt), lastActivitySource,
          } });
        }
        if (data?.agent_task_pending || data?.voice_text_pending) lastSpeechAt = now;
        if (idleTimeoutMs > 0 && now - lastSpeechAt >= idleTimeoutMs) {
          await endCall("idle_timeout");
        } else if (isVoiceSessionActive()) {
          inactiveStreak = 0;
        } else if (++inactiveStreak >= END_CONFIRM_POLLS) {
          diagSnapshot("voice_ended");
          await endCall("ended");
        }
      }

      await sleep(LOOP_POLL_MS);
    }
  }

  watchLoop();
})();
