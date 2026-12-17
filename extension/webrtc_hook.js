(() => {
  if (window.__aliceGptWebRtcHooked || !window.RTCPeerConnection) {
    return;
  }
  window.__aliceGptWebRtcHooked = true;

  const OrigPC = window.RTCPeerConnection;
  const decoder = new TextDecoder("utf-8", { fatal: false });

  const buffers = new Map();
  const hookedChannels = new WeakSet();
  const sendChannels = new Set();
  const pendingRelays = new Map();
  const activePeers = new Set();
  const lastAudioSample = new WeakMap();
  const seenDiagTypes = new Set();

  function emit(payload) {
    window.postMessage({ source: "alice-gpt-hook", ...payload }, location.origin);
  }

  function emitTranscript(id, text) {
    if (!text || typeof text !== "string") return;
    emit({ kind: "transcript", id: String(id || "default"), text });
  }

  function emitActivity() {
    emit({ kind: "activity" });
  }

  function reportTypeOnce(transport, typeName) {
    const key = `${transport}:${typeName}`;
    if (seenDiagTypes.has(key) || seenDiagTypes.size >= 25) return;
    seenDiagTypes.add(key);
    emit({ kind: "hook_diag", transport, eventType: typeName });
  }

  function extractJsonObjects(raw) {
    let text = "";
    if (typeof raw === "string") {
      text = raw;
    } else if (raw instanceof ArrayBuffer || ArrayBuffer.isView(raw)) {
      text = decoder.decode(raw);
    } else {
      return [];
    }

    const start = text.indexOf("{");
    if (start === -1) return [];

    const candidate = text.slice(start);
    try {
      return [JSON.parse(candidate)];
    } catch {
      const end = candidate.lastIndexOf("}");
      if (end > 0) {
        try {
          return [JSON.parse(candidate.slice(0, end + 1))];
        } catch {
          return [];
        }
      }
      return [];
    }
  }

  function transcriptId(msg, item = msg.item) {
    return String(item?.id || msg.item_id || msg.response_id || msg.response?.id || msg.id || "default");
  }

  function emitAssistantItem(msg, item) {
    if (item?.role !== "assistant" || !Array.isArray(item.content)) return;
    const id = transcriptId(msg, item);
    const text = item.content.map((part) => part?.transcript || part?.text || "").filter(Boolean).join(" ");
    if (text) {
      buffers.delete(id);
      emitTranscript(id, text);
    }
  }

  // ChatGPT voice wraps its web-client events in data_message. A chat_message_delta
  // carries a JSON patch for a message, with repeated fields omitted by the sender.
  function applyChatPatch(current, patch) {
    const { op, path, value } = patch;
    if (op === "patch") {
      if (!Array.isArray(value)) return current;
      const base = path.replace(/\/$/, "");
      return value.reduce((result, part) => applyChatPatch(result, {
        op: part.o ?? part.op,
        path: base + (part.p ?? part.path ?? ""),
        value: part.v ?? part.value,
      }), current);
    }

    const keys = path ? path.slice(1).split("/").map((key) => key.replace(/~1/g, "/").replace(/~0/g, "~")) : [];
    if ((path && !path.startsWith("/")) || keys.length > 20 || keys.some(
      (key) => ["__proto__", "constructor", "prototype"].includes(key) || (/^\d+$/.test(key) && Number(key) > 500)
    )) return current;

    const root = { message: current };
    let target = root;
    let key = "message";
    for (const child of keys) {
      if (!Object.hasOwn(target, key) || !target[key] || typeof target[key] !== "object") {
        target[key] = /^\d+$/.test(child) ? [] : {};
      }
      target = target[key];
      key = child;
    }

    const previous = Object.hasOwn(target, key) ? target[key] : undefined;
    switch (op) {
      case "add":
        if (Array.isArray(target)) target.splice(Number(key), 0, value);
        else target[key] = value;
        break;
      case "replace":
        target[key] = value;
        break;
      case "append":
        if (typeof previous === "string" && typeof value === "string") target[key] = previous + value;
        else if (Array.isArray(previous)) previous.push(...(Array.isArray(value) ? value : [value]));
        else target[key] = value;
        break;
      case "remove":
        if (Array.isArray(target)) target.splice(Number(key), 1);
        else delete target[key];
        break;
      case "truncate":
        if (typeof previous === "string" || Array.isArray(previous)) target[key] = previous.slice(0, value);
        break;
    }
    return root.message;
  }

  function emitChatMessage(message, state) {
    const parts = message?.content?.parts;
    if (!Array.isArray(parts)) return;
    const role = message?.author?.role;
    if (role === "user") {
      if (parts.some((part) => part?.content_type === "audio_transcription" && part.direction === "in")) {
        emitActivity();
      }
      return;
    }
    if (role !== "assistant") return;
    const text = parts.map((part) => {
      if (typeof part === "string") return part;
      if (part?.content_type === "audio_transcription" && part.direction === "out") return part.text;
      return "";
    }).filter(Boolean).join(" ");
    if (!text || typeof message.id !== "string" || state.textById.get(message.id) === text) return;
    state.textById.set(message.id, text);
    if (state.textById.size > 100) state.textById.delete(state.textById.keys().next().value);
    emitActivity();
    emitTranscript(message.id, text);
  }

  function handleChatEvent(msg, state) {
    if (msg.type === "user_transcription_text") {
      emitActivity();
    } else if (msg.type === "full_chat_message") {
      emitChatMessage(msg.payload?.message, state);
    } else if (msg.type === "chat_message_delta") {
      const delta = msg.payload?.delta;
      if (!delta || typeof delta !== "object") return;
      const previous = state.previousPatch;
      const patch = {
        channel: delta.c ?? delta.channel ?? previous.channel,
        op: delta.o ?? delta.op ?? previous.op,
        path: delta.p ?? delta.path ?? previous.path,
        value: delta.v ?? delta.value,
      };
      if (!Number.isSafeInteger(patch.channel) || patch.channel < 0 || typeof patch.path !== "string") return;
      state.previousPatch = patch;
      const message = applyChatPatch(state.messages.get(patch.channel), patch);
      state.messages.set(patch.channel, message);
      if (state.messages.size > 100) state.messages.delete(state.messages.keys().next().value);
      emitChatMessage(message?.message ?? message, state);
    }
  }

  function handleMessagePayload(raw, transport, state, depth = 0) {
    for (const msg of extractJsonObjects(raw)) {
      if (!msg || typeof msg !== "object") continue;
      const type = String(msg.type || msg.event || "");
      if (type) reportTypeOnce(transport, type);
      if (type === "error" || msg.error) {
        emit({
          kind: "hook_diag",
          transport: `${transport}:error`,
          eventType: JSON.stringify(msg.error || msg).slice(0, 300),
        });
      }
      if (type === "data_message" && depth < 2) {
        if (typeof msg.data === "string") {
          handleMessagePayload(msg.data, transport, state, depth + 1);
        }
        continue;
      }
      if (type === "relay_message_processed") {
        const id = msg.payload?.message_id;
        if (pendingRelays.has(id)) {
          clearTimeout(pendingRelays.get(id));
          pendingRelays.delete(id);
          emit({ kind: "hook_diag", transport: "voice_relay", eventType: "acknowledged" });
        }
      }
      handleChatEvent(msg, state);

      if (type === "input_audio_buffer.speech_started" || type === "input_audio_buffer.speech_stopped") {
        emitActivity();
        continue;
      }
      if (msg.role === "user" || msg.item?.role === "user" || type.includes("input_audio")) continue;

      const id = transcriptId(msg);
      const isAssistantText = /^response\.(?:audio_transcript|output_audio_transcript|text|output_text)\./.test(type);
      if (isAssistantText && type.endsWith(".delta") && typeof msg.delta === "string") {
        const next = ((buffers.get(id) || "") + msg.delta).slice(-8192);
        buffers.set(id, next);
        if (buffers.size > 100) buffers.delete(buffers.keys().next().value);
        emitTranscript(id, next);
      } else if (isAssistantText && type.endsWith(".done")) {
        const full = msg.transcript || msg.text || buffers.get(id);
        buffers.delete(id);
        emitTranscript(id, full);
      } else if (msg.item) {
        emitAssistantItem(msg, msg.item);
      } else if (Array.isArray(msg.response?.output)) {
        for (const item of msg.response.output) emitAssistantItem(msg, item);
      } else if (msg.role === "assistant") {
        emitTranscript(id, msg.transcript || msg.text);
      }
    }
  }

  function describeOutgoingPayload(raw) {
    for (const msg of extractJsonObjects(raw)) {
      if (!msg || typeof msg !== "object") continue;
      const type = String(msg.type || msg.event || "json");
      const keys = Object.keys(msg).slice(0, 6).join(",");
      return `${type}(${keys})`;
    }
    return typeof raw === "string" ? `str(${raw.length})` : "bin";
  }

  function attachChannel(dc) {
    if (!dc || hookedChannels.has(dc)) return;
    hookedChannels.add(dc);
    reportTypeOnce("dc_open", String(dc.label || "unnamed"));

    if (typeof dc.send === "function") {
      const origSend = dc.send.bind(dc);
      dc.send = (data) => {
        const [packet] = extractJsonObjects(data);
        if (packet?.type === "data_message" && typeof packet.data === "string") {
          sendChannels.add(dc);
        }
        reportTypeOnce(`dc_send:${dc.label || ""}`, describeOutgoingPayload(data));
        return origSend(data);
      };
    }

    dc.addEventListener("close", () => {
      sendChannels.delete(dc);
    });

    const state = {
      messages: new Map(),
      textById: new Map(),
      previousPatch: { channel: 0, op: "add", path: "" },
    };
    dc.addEventListener("message", async (ev) => {
      try {
        const data = ev.data instanceof Blob ? await ev.data.text() : ev.data;
        handleMessagePayload(data, `dc:${dc.label || ""}`, state);
      } catch {
        // Never interfere with ChatGPT WebRTC channel
      }
    });
  }

  function relayVoiceText(text) {
    const dc = [...sendChannels].reverse().find((channel) => channel.readyState === "open");
    if (!dc) {
      emit({ kind: "hook_diag", transport: "voice_relay", eventType: "channel_unavailable" });
      return;
    }

    const id = crypto.randomUUID();
    const message = {
      id,
      author: { role: "user" },
      content: { content_type: "text", parts: [text] },
      metadata: {},
    };
    const event = { type: "relay_message", payload: { type: "relay_message", message } };
    try {
      dc.send(JSON.stringify({ type: "data_message", data: JSON.stringify(event) }));
      pendingRelays.set(id, setTimeout(() => {
        pendingRelays.delete(id);
        emit({ kind: "hook_diag", transport: "voice_relay", eventType: "ack_timeout" });
      }, 12000));
      emit({ kind: "hook_diag", transport: "voice_relay", eventType: "submitted" });
    } catch {
      emit({ kind: "hook_diag", transport: "voice_relay", eventType: "send_failed" });
    }
  }

  window.addEventListener("message", (ev) => {
    if (ev.source !== window || ev.origin !== location.origin || ev.data?.source !== "alice-gpt-content") {
      return;
    }
    if (ev.data.kind === "inject_text" && typeof ev.data.text === "string") {
      const text = ev.data.text.trim();
      if (text && text.length <= 2000) relayVoiceText(text);
    }
  });

  // Measure inbound audio power over each sample so low-level noise does not reset the timer.
  setInterval(async () => {
    syncRtcDomState();
    for (const pc of Array.from(activePeers)) {
      if (pc.connectionState === "closed" || pc.connectionState === "failed") {
        activePeers.delete(pc);
        continue;
      }
      try {
        const stats = await pc.getStats();
        let prevMap = lastAudioSample.get(pc);
        if (!prevMap) {
          prevMap = new Map();
          lastAudioSample.set(pc, prevMap);
        }
        stats.forEach((report) => {
          if (report.type !== "inbound-rtp" || (report.kind || report.mediaType) !== "audio") return;
          const current = { energy: Number(report.totalAudioEnergy), duration: Number(report.totalSamplesDuration) };
          const previous = prevMap.get(report.id);
          prevMap.set(report.id, current);
          const duration = current.duration - previous?.duration;
          const power = duration > 0 ? (current.energy - previous.energy) / duration : 0;
          // The instantaneous audioLevel can retain the last loud sample when packets stop.
          if (power > 0.0004) emitActivity();
        });
      } catch {
        // Ignore transient WebRTC stats errors
      }
    }
  }, 1000);

  function syncRtcDomState() {
    let anyActive = false;
    for (const pc of activePeers) {
      if (pc.connectionState !== "connected") continue;
      const receivers = pc.getReceivers ? pc.getReceivers() : [];
      const hasLiveAudio = receivers.some(
        (r) => r.track && r.track.kind === "audio" && r.track.readyState === "live"
      );
      if (hasLiveAudio) {
        anyActive = true;
        break;
      }
    }
    if (document.documentElement) {
      document.documentElement.dataset.aliceGptRtc = anyActive ? "1" : "0";
    }
  }

  const remoteAudioTracks = new WeakSet();
  const watchedAudioElements = new WeakSet();
  const srcObject = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, "srcObject");

  if (srcObject?.configurable && srcObject.get && srcObject.set) {
    function restoreVoiceVolume() {
      const stream = srcObject.get.call(this);
      if (this.volume < 1 && stream instanceof MediaStream &&
          stream.getAudioTracks().some((track) => remoteAudioTracks.has(track) && track.readyState === "live")) {
        const reducedVolume = this.volume;
        this.volume = 1;
        reportTypeOnce("voice_playback", `restored_from_${Math.round(reducedVolume * 100)}_percent`);
      }
    }

    Object.defineProperty(HTMLMediaElement.prototype, "srcObject", {
      ...srcObject,
      set(stream) {
        srcObject.set.call(this, stream);
        if (!stream || !(stream instanceof MediaStream) ||
            !stream.getAudioTracks().some((track) => remoteAudioTracks.has(track))) return;
        if (!watchedAudioElements.has(this)) {
          watchedAudioElements.add(this);
          this.addEventListener("volumechange", restoreVoiceVolume);
        }
        restoreVoiceVolume.call(this);
      },
    });
  }

  class HookedRTCPeerConnection extends OrigPC {
    constructor(...args) {
      super(...args);
      activePeers.add(this);
      this.addEventListener("track", (event) => {
        if (event.track.kind === "audio") remoteAudioTracks.add(event.track);
      });
      reportTypeOnce("pc", "created");
      this.addEventListener("datachannel", (ev) => attachChannel(ev.channel));
      this.addEventListener("connectionstatechange", () => {
        reportTypeOnce("pc_state", String(this.connectionState || ""));
        if (this.connectionState === "closed" || this.connectionState === "failed") {
          activePeers.delete(this);
        }
        syncRtcDomState();
      });
      syncRtcDomState();
    }

    createDataChannel(label, options) {
      const dc = super.createDataChannel(label, options);
      attachChannel(dc);
      return dc;
    }
  }

  window.RTCPeerConnection = HookedRTCPeerConnection;
  if (window.webkitRTCPeerConnection === OrigPC) {
    window.webkitRTCPeerConnection = HookedRTCPeerConnection;
  }
  reportTypeOnce("hook", "ready");
})();
