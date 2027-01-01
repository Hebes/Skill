/* 便携版 TTS 前端：分句分段、顺序预加载、失败重试、暂停/继续 */
(function () {
  'use strict';

  const MAX_CHUNK = 220;     // 每段最多字数
  const FIRST_CHUNK = 80;    // 首段更短，加快第一次出声
  let preloadAhead = 2;      // 预加载后面几段：默认值，启动时从 /health 读取 config.json 的 preload_ahead 覆盖
  const RETRIES = 2;         // 正式播放每段失败重试次数
  const LS_VOICE = 'portable_tts_voice';
  const LS_SPEED = 'portable_tts_speed';
  const IDLE_HINT = '粘贴文本后点击「开始朗读」';

  const els = {
    text: document.getElementById('text'),
    counter: document.getElementById('counter'),
    voice: document.getElementById('voice'),
    speed: document.getElementById('speed'),
    style: document.getElementById('style'),
    mainBtn: document.getElementById('main-btn'),
    stopBtn: document.getElementById('stop-btn'),
    bar: document.getElementById('bar'),
    progress: document.getElementById('progress'),
    progressText: document.getElementById('progress-text'),
    status: document.getElementById('status'),
    audio: document.getElementById('audio'),
    channel: document.getElementById('channel'),
    fileBtn: document.getElementById('file-btn'),
    fileInput: document.getElementById('file-input'),
  };

  const state = {
    chunks: [],
    index: 0,
    token: 0,
    status: 'idle', // idle | loading | playing | paused | error | done
    maxChars: 3000,
    session: null,
    voicesReady: null,
    sayId: null, // 当前正在朗读的插件投递 id（手动朗读为 null）
    sayGroup: null, // 当前插件投递所属分组（同一条回复的多段顺序播放）
    sayQueue: [], // 等待播放的同组后续分段
  };

  function makeSession(token, speed = null) {
    return { token, speed, urls: new Map(), pending: new Map(), aborts: new Map() };
  }
  state.session = makeSession(0);

  const abortError = () => new DOMException('aborted', 'AbortError');
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  /* 朗读状态回报（语音唤醒插件用它判断 TTS 是否读完） */
  function reportSay(id, phase) {
    if (id == null) return;
    try {
      fetch('/v1/say/state', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        keepalive: true,
        body: JSON.stringify({ id: Number(id), state: phase }),
      }).catch(() => {});
    } catch (_) { /* ignore */ }
  }

  function fmtTime(sec) {
    if (!isFinite(sec) || sec < 0) sec = 0;
    sec = Math.floor(sec);
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
  }

  /* ---------------- 文本切分 ---------------- */

  const ENDERS = '。！？!?；;…\n';
  const CLOSERS = '”’」』）)》】"\'';
  const SPEAKABLE_RE = /[\p{L}\p{N}]/u; // 至少含一个可朗读的字母/数字/汉字

  function splitSentences(line) {
    const out = [];
    let start = 0;
    let carry = ''; // 纯标点片段先存着，并入下一句；整行纯标点则丢弃
    const push = (piece) => {
      if (!piece) return;
      if (SPEAKABLE_RE.test(piece)) {
        out.push(carry + piece);
        carry = '';
      } else {
        carry += piece;
      }
    };
    for (let i = 0; i < line.length; i++) {
      if (ENDERS.includes(line[i])) {
        let j = i + 1;
        while (j < line.length && (ENDERS.includes(line[j]) || CLOSERS.includes(line[j]))) j++;
        push(line.slice(start, j).trim());
        start = j;
        i = j - 1;
      }
    }
    push(line.slice(start).trim());
    if (carry) {
      if (out.length) out[out.length - 1] += carry;
    }
    return out;
  }

  function splitLong(sentence, limit) {
    if (sentence.length <= limit) return [sentence];
    const parts = sentence.match(/[^，,、：:]+[，,、：:]*/g) || [sentence];
    const out = [];
    let buf = '';
    for (const part of parts) {
      if (part.length > limit) {
        if (buf) { out.push(buf); buf = ''; }
        for (let k = 0; k < part.length; k += limit) out.push(part.slice(k, k + limit));
        continue;
      }
      if (buf && (buf.length + part.length) > limit) {
        out.push(buf);
        buf = part;
      } else {
        buf += part;
      }
    }
    if (buf) out.push(buf);
    return out;
  }

  function buildChunks(text) {
    const paras = text.replace(/\r\n?/g, '\n').split(/\n+/).map((s) => s.trim()).filter(Boolean);
    const units = [];
    for (const para of paras) {
      for (const sentence of splitSentences(para)) units.push(sentence);
    }
    const chunks = [];
    if (!units.length) return chunks;
    // 首段切短：先合成并播放第一小段，后面的段在播放时预加载
    const head = splitLong(units.shift(), FIRST_CHUNK);
    chunks.push(head[0]);
    let cur = '';
    for (const unit of head.slice(1).concat(units)) {
      for (const part of splitLong(unit, MAX_CHUNK)) {
        if (cur && (cur.length + part.length) > MAX_CHUNK) {
          chunks.push(cur);
          cur = part;
        } else {
          cur += part;
        }
      }
    }
    if (cur) chunks.push(cur);
    return chunks;
  }

  /* ---------------- UI 辅助 ---------------- */

  function setStatus(kind, text) {
    els.status.dataset.kind = kind;
    els.status.textContent = text;
  }

  function updateCounter() {
    const len = els.text.value.length;
    els.counter.textContent = `${len} / ${state.maxChars} 字`;
    els.counter.classList.toggle('over', len > state.maxChars);
  }

  /* 导入 TXT：自动识别 UTF-8 / UTF-16 / GB18030 编码 */
  const TXT_MAX_BYTES = 10 * 1024 * 1024;

  function decodeTxt(buf) {
    const bytes = new Uint8Array(buf);
    if (bytes[0] === 0xef && bytes[1] === 0xbb && bytes[2] === 0xbf) {
      return new TextDecoder('utf-8').decode(bytes.subarray(3));
    }
    if (bytes[0] === 0xff && bytes[1] === 0xfe) {
      return new TextDecoder('utf-16le').decode(bytes.subarray(2));
    }
    if (bytes[0] === 0xfe && bytes[1] === 0xff) {
      return new TextDecoder('utf-16be').decode(bytes.subarray(2));
    }
    try {
      return new TextDecoder('utf-8', { fatal: true }).decode(bytes);
    } catch (_) { /* 不是 UTF-8，尝试 GB18030 */ }
    try {
      return new TextDecoder('gb18030').decode(bytes);
    } catch (_) { /* 浏览器不支持 GB18030 */ }
    return new TextDecoder('utf-8').decode(bytes);
  }

  async function importTxtFile(file) {
    if (file.size > TXT_MAX_BYTES) {
      setStatus('error', 'TXT 文件过大（上限 10 MB）');
      return;
    }
    const text = decodeTxt(await file.arrayBuffer()).replace(/\r\n?/g, '\n').trim();
    if (!text) {
      setStatus('error', 'TXT 文件里没有可朗读的文本');
      return;
    }
    if (state.status !== 'idle' && state.status !== 'done') {
      stopReading('已导入新文档，点击「开始朗读」');
    } else {
      resetEngine();
      state.status = 'idle';
      updateButtons();
      updateProgress();
    }
    els.text.value = text;
    updateCounter();
    const over = text.length > state.maxChars ? '，超出上限将自动分段朗读' : '';
    setStatus('idle', `已导入 ${file.name}（${text.length} 字）${over}，点击「开始朗读」`);
  }

  function updateButtons() {
    const s = state.status;
    const labels = {
      idle: '开始朗读',
      loading: '合成中…',
      playing: '暂停',
      paused: '继续',
      error: '重试本段',
      done: '重新朗读',
    };
    els.mainBtn.textContent = labels[s] || '开始朗读';
    els.mainBtn.disabled = s === 'loading';
    els.stopBtn.disabled = s === 'idle' || s === 'done';
  }

  function updateProgress() {
    const total = state.chunks.length;
    const audio = els.audio;
    if (!total) {
      els.bar.style.width = '0%';
      els.progress.setAttribute('aria-valuenow', '0');
      els.progress.setAttribute('aria-valuetext', '第 0/0 段');
      els.progressText.textContent = '第 0/0 段 · 00:00';
      return;
    }
    if (state.status === 'done') {
      els.bar.style.width = '100%';
      els.progress.setAttribute('aria-valuenow', '100');
      els.progress.setAttribute('aria-valuetext', `第 ${total}/${total} 段，完成`);
      els.progressText.textContent = `第 ${total}/${total} 段 · 完成`;
      return;
    }
    const dur = audio.duration;
    const cur = audio.currentTime || 0;
    const part = (isFinite(dur) && dur > 0) ? Math.min(1, cur / dur) : 0;
    const shownIndex = state.status === 'idle' ? 0 : Math.min(state.index, total - 1);
    const frac = Math.max(0, Math.min(1, (shownIndex + part) / total));
    els.bar.style.width = `${(frac * 100).toFixed(1)}%`;
    els.progress.setAttribute('aria-valuenow', String(Math.round(frac * 100)));
    const displayIndex = state.status === 'idle' ? 0 : state.index + 1;
    const timeText = (isFinite(dur) && dur > 0)
      ? `${fmtTime(cur)} / ${fmtTime(dur)}`
      : fmtTime(cur);
    els.progressText.textContent = `第 ${displayIndex}/${total} 段 · ${timeText}`;
    els.progress.setAttribute('aria-valuetext', `第 ${displayIndex}/${total} 段，${timeText}`);
  }

  /* ---------------- 音频请求（按会话隔离） ---------------- */

  async function fetchChunk(i, session, retries = RETRIES) {
    if (session.urls.has(i)) return session.urls.get(i);
    if (session.pending.has(i)) {
      try {
        return await session.pending.get(i);
      } catch (err) {
        if (err && err.name === 'AbortError') throw err;
        // 预加载失败时不缓存失败，继续走下面正式的带重试流程
      }
    }

    const task = (async () => {
      let lastErr = null;
      for (let attempt = 0; attempt <= retries; attempt++) {
        if (session.token !== state.token) throw abortError();
        const ctrl = new AbortController();
        session.aborts.set(i, ctrl);
        try {
          const res = await fetch('/v1/audio/speech', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            signal: ctrl.signal,
            body: JSON.stringify({
              input: state.chunks[i],
              voice: els.voice.value || 'zh-CN-YunxiNeural',
              speed: session.speed ?? (parseFloat(els.speed.value) || 1.0),
              style: 'general',
              pitch: '0',
            }),
          });
          if (session.token !== state.token) throw abortError();
          if (!res.ok) {
            let msg = `HTTP ${res.status}`;
            try {
              const data = await res.json();
              if (data && data.error) msg = data.error;
            } catch (_) { /* ignore */ }
            throw new Error(msg);
          }
          const blob = await res.blob();
          if (session.token !== state.token) throw abortError();
          if (!blob.size) throw new Error('服务返回了空音频');
          const url = URL.createObjectURL(blob);
          if (session.token !== state.token) {
            URL.revokeObjectURL(url);
            throw abortError();
          }
          session.urls.set(i, url);
          return url;
        } catch (err) {
          if (err && err.name === 'AbortError') throw err;
          lastErr = err;
          if (attempt < retries) await sleep(700 * (attempt + 1));
        } finally {
          if (session.aborts.get(i) === ctrl) session.aborts.delete(i);
        }
      }
      throw lastErr || new Error('合成失败');
    })();

    session.pending.set(i, task);
    try {
      return await task;
    } finally {
      if (session.pending.get(i) === task) session.pending.delete(i);
    }
  }

  function preloadFrom(start, session) {
    const limit = Math.min(start + preloadAhead, state.chunks.length);
    for (let i = start; i < limit; i++) {
      if (session.urls.has(i) || session.pending.has(i)) continue;
      // 并行预加载；单段失败不打扰播放，轮到它时再走完整重试
      fetchChunk(i, session, 0).catch(() => {});
    }
  }

  function stopAudioElement() {
    try { els.audio.pause(); } catch (_) { /* ignore */ }
    els.audio.removeAttribute('src');
    try { els.audio.load(); } catch (_) { /* ignore */ }
  }

  function revokeSessionUrls(session) {
    for (const url of session.urls.values()) {
      try { URL.revokeObjectURL(url); } catch (_) { /* ignore */ }
    }
    session.urls.clear();
  }

  function dropChunkUrl(i) {
    const session = state.session;
    const url = session.urls.get(i);
    if (url) {
      session.urls.delete(i);
      try { URL.revokeObjectURL(url); } catch (_) { /* ignore */ }
    }
  }

  function failChunk(i, message) {
    const failedSay = state.sayId;
    state.sayId = null;
    state.sayQueue = [];
    state.sayGroup = null;
    reportSay(failedSay, 'error');
    dropChunkUrl(i);
    stopAudioElement();
    state.status = 'error';
    setStatus('error', message);
    updateButtons();
    updateProgress();
  }

  /* ---------------- 播放流程 ---------------- */

  async function playChunk(i, session) {
    if (session.token !== state.token) return;
    if (i >= state.chunks.length) { finishReading(); return; }

    stopAudioElement();
    state.index = i;
    state.status = 'loading';
    setStatus('loading', `正在合成第 ${i + 1}/${state.chunks.length} 段……`);
    updateButtons();
    updateProgress();

    let url;
    try {
      url = await fetchChunk(i, session);
    } catch (err) {
      if (session.token !== state.token || (err && err.name === 'AbortError')) return;
      failChunk(i, `第 ${i + 1} 段合成失败：${(err && err.message) || '网络错误'}`);
      return;
    }
    if (session.token !== state.token) return;

    els.audio.src = url;
    els.audio.currentTime = 0;
    state.status = 'playing';
    setStatus('playing', `正在朗读 第 ${i + 1}/${state.chunks.length} 段`);
    updateButtons();
    updateProgress();
    preloadFrom(i + 1, session);

    try {
      await els.audio.play();
    } catch (err) {
      if (session.token !== state.token) return;
      if (err && err.name === 'NotAllowedError') {
        // 自动播放被浏览器拦截（常见于 iOS / Safari）
        if (state.status === 'playing') {
          state.status = 'paused';
          setStatus('paused', '已就绪，点击「继续」开始播放');
          updateButtons();
        }
        return;
      }
      if (err && err.name === 'AbortError') return;
      if (state.status === 'playing') {
        failChunk(i, `第 ${i + 1} 段音频播放失败，点击「重试本段」`);
      }
    }
  }

  function finishReading() {
    const doneSay = state.sayId;
    state.sayId = null;
    reportSay(doneSay, 'done');
    state.status = 'done';
    stopAudioElement();
    revokeSessionUrls(state.session);
    // 同一条回复还有后续分段：直接接着播下一段
    if (state.sayQueue.length && playNextSay()) return;
    state.sayGroup = null;
    setStatus('done', '朗读完成');
    updateButtons();
    updateProgress();
  }

  function resetEngine(speed = null) {
    const old = state.session;
    state.token++;
    for (const ctrl of old.aborts.values()) {
      try { ctrl.abort(); } catch (_) { /* ignore */ }
    }
    old.aborts.clear();
    old.pending.clear();
    stopAudioElement();
    revokeSessionUrls(old);
    state.session = makeSession(state.token, speed);
    state.chunks = [];
    state.index = 0;
  }

  function stopReading(message) {
    const stoppedSay = state.sayId;
    state.sayId = null;
    state.sayQueue = [];
    state.sayGroup = null;
    reportSay(stoppedSay, 'stopped');
    resetEngine();
    state.status = 'idle';
    setStatus('idle', message || '已停止');
    updateButtons();
    updateProgress();
  }

  /* ---------------- 控制流程 ---------------- */

  function startText(text, speed = null, sayId = null) {
    const chunks = buildChunks(text);
    if (!chunks.length) {
      setStatus('error', '没有可朗读的文本');
      return;
    }
    const prevSay = state.sayId;
    if (prevSay != null && prevSay !== sayId) reportSay(prevSay, 'stopped');
    if (sayId == null) {
      // 手动朗读打断插件投递的队列
      state.sayQueue = [];
      state.sayGroup = null;
    }
    resetEngine(speed);
    state.sayId = sayId;
    if (sayId != null) reportSay(sayId, 'playing');
    state.chunks = chunks;
    state.status = 'loading';
    state.index = 0;
    playChunk(0, state.session);
  }

  function startReading() {
    const text = els.text.value.trim();
    if (!text) {
      setStatus('error', '请先粘贴或输入要朗读的文本');
      els.text.focus();
      return;
    }
    startText(text);
    updateCounter();
  }

  /* ---------------- 插件投递通道 ---------------- */

  // 多个同源标签页时，只让「通道已连接」的页面朗读，避免重音。
  // 断线时释放锁，让其他已连接页面接手；拿到锁之前到达的投递先等待。
  let sayLeaderReady = Promise.resolve(false);
  let leaderAbort = null;

  function releaseSayLeader() {
    if (leaderAbort) {
      try { leaderAbort.abort(); } catch (_) { /* ignore */ }
      leaderAbort = null;
    }
    sayLeaderReady = new Promise(() => {}); // 失去锁：之后的投递不再处理，直到重新拿到锁
  }

  function claimSayLeader() {
    releaseSayLeader();
    if (!navigator.locks || typeof navigator.locks.request !== 'function') {
      sayLeaderReady = Promise.resolve(true);
      return;
    }
    const ctrl = new AbortController();
    leaderAbort = ctrl;
    sayLeaderReady = new Promise((resolve) => {
      let settled = false;
      const ok = () => { if (!settled) { settled = true; resolve(true); } };
      try {
        navigator.locks.request('portable-tts-say-leader', { mode: 'exclusive', signal: ctrl.signal }, () => {
          if (ctrl.signal.aborted) return;
          ok();
          return new Promise((done) => {
            if (ctrl.signal.aborted) { done(); return; }
            ctrl.signal.addEventListener('abort', done, { once: true });
          });
        }).catch(() => {
          // 浏览器不支持 AbortSignal 等异常时降级：当作已拿到锁
          if (!ctrl.signal.aborted) ok();
        });
      } catch (_) {
        ok();
      }
    });
  }

  function setChannel(stateName, text) {
    if (!els.channel) return;
    els.channel.dataset.state = stateName;
    els.channel.textContent = text;
  }

  function sayGroupOf(item) {
    return (item && typeof item.group === 'string' && item.group) ? item.group : String(item && item.id);
  }

  async function handleSay(event) {
    let item;
    try {
      item = JSON.parse(event.data);
    } catch (_) {
      return;
    }
    const text = (item && typeof item.text === 'string') ? item.text.trim() : '';
    if (!text) return;
    const group = sayGroupOf(item);
    // 同一组的后续分段排队；新的一组直接打断当前朗读
    if (state.sayId != null && state.sayGroup === group) {
      state.sayQueue.push(item);
      return;
    }
    if (!(await sayLeaderReady)) return;
    if (state.sayId != null && state.sayGroup === group) {
      state.sayQueue.push(item);
      return;
    }
    state.sayQueue = [];
    state.sayGroup = group;
    await startSay(item);
  }

  async function startSay(item) {
    if (state.voicesReady) {
      try { await state.voicesReady; } catch (_) { /* ignore */ }
    }
    const text = (item && typeof item.text === 'string') ? item.text.trim() : '';
    if (!text) {
      if (!playNextSay()) {
        state.status = 'done';
        setStatus('done', '朗读完成');
        updateButtons();
        updateProgress();
      }
      return;
    }
    if (typeof item.voice === 'string' && Array.from(els.voice.options).some((o) => o.value === item.voice)) {
      els.voice.value = item.voice;
    }
    let speed = null;
    if (item.speed != null) {
      const sp = Number(item.speed);
      if (isFinite(sp) && sp > 0) {
        const opt = Array.from(els.speed.options).find((o) => Math.abs(parseFloat(o.value) - sp) < 0.001);
        if (opt) {
          els.speed.value = opt.value;
        } else {
          speed = Math.max(0.5, Math.min(2.0, sp));
        }
      }
    }
    startText(text, speed, item.id);
  }

  function playNextSay() {
    while (state.sayQueue.length) {
      const next = state.sayQueue.shift();
      if (sayGroupOf(next) !== state.sayGroup) continue;
      startSay(next).catch(() => {});
      return true;
    }
    state.sayGroup = null;
    return false;
  }

  let sayReconnectTimer = null;
  let sayRetryMs = 1500;

  function connectSayChannel() {
    if (typeof window.EventSource !== 'function') {
      setChannel('error', '插件通道：当前浏览器不支持');
      return;
    }
    if (sayReconnectTimer) {
      clearTimeout(sayReconnectTimer);
      sayReconnectTimer = null;
    }
    const es = new EventSource('/v1/say/events');
    es.onopen = () => {
      sayRetryMs = 1500;
      setChannel('ok', '插件通道：已连接，可自动朗读');
      claimSayLeader();
    };
    es.onerror = () => {
      // 不依赖浏览器自带重连：关掉旧连接，定时新建，避免服务重启后一直失联
      try { es.close(); } catch (_) { /* ignore */ }
      releaseSayLeader();
      const waitSec = Math.max(1, Math.round(sayRetryMs / 1000));
      setChannel('error', `插件通道：已断开，${waitSec} 秒后重连…`);
      sayReconnectTimer = setTimeout(connectSayChannel, sayRetryMs);
      sayRetryMs = Math.min(10000, Math.round(sayRetryMs * 1.6));
    };
    es.addEventListener('say', (event) => {
      handleSay(event).catch(() => {});
    });
  }

  function pauseReading() {
    if (state.status !== 'playing') return;
    state.status = 'paused';
    reportSay(state.sayId, 'paused');
    try { els.audio.pause(); } catch (_) { /* ignore */ }
    setStatus('paused', `已暂停 第 ${state.index + 1}/${state.chunks.length} 段`);
    updateButtons();
  }

  function resumeReading() {
    if (state.status === 'error') {
      playChunk(state.index, state.session);
      return;
    }
    if (state.status !== 'paused') return;
    const session = state.session;
    if (!els.audio.getAttribute('src') || state.index >= state.chunks.length) {
      playChunk(state.index, session);
      return;
    }
    state.status = 'playing';
    reportSay(state.sayId, 'playing');
    setStatus('playing', `正在朗读 第 ${state.index + 1}/${state.chunks.length} 段`);
    updateButtons();
    const p = els.audio.play();
    if (p && typeof p.catch === 'function') {
      p.catch((err) => {
        if (session.token !== state.token) return;
        if (err && err.name === 'AbortError') return;
        if (err && err.name === 'NotAllowedError') {
          if (state.status === 'playing') {
            state.status = 'paused';
            setStatus('paused', '已就绪，点击「继续」开始播放');
            updateButtons();
          }
          return;
        }
        if (state.status === 'playing') {
          failChunk(state.index, `第 ${state.index + 1} 段音频播放失败，点击「重试本段」`);
        }
      });
    }
  }

  function handleMainClick() {
    switch (state.status) {
      case 'idle':
      case 'done':
        startReading();
        break;
      case 'playing':
        pauseReading();
        break;
      case 'paused':
      case 'error':
        resumeReading();
        break;
      default:
        break;
    }
  }

  /* ---------------- 设置记忆 ---------------- */

  function saveSettings() {
    try {
      if (els.voice.value) localStorage.setItem(LS_VOICE, els.voice.value);
      localStorage.setItem(LS_SPEED, els.speed.value);
    } catch (_) { /* ignore */ }
  }

  function handleSettingChange() {
    saveSettings();
    if (state.chunks.length && state.status !== 'idle' && state.status !== 'done') {
      stopReading('设置已更改，点击「开始朗读」重新开始');
    }
  }

  /* ---------------- 初始化 ---------------- */

  async function initVoices() {
    try {
      const res = await fetch('/v1/voices');
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      const voices = Array.isArray(data && data.voices) ? data.voices : [];
      if (!voices.length) throw new Error('音色列表为空');
      els.voice.innerHTML = '';
      for (const v of voices) {
        const opt = document.createElement('option');
        opt.value = v.id;
        opt.textContent = v.name;
        els.voice.appendChild(opt);
      }
      let saved = null;
      try { saved = localStorage.getItem(LS_VOICE); } catch (_) { /* ignore */ }
      const ids = Array.from(els.voice.options).map((o) => o.value);
      let want = saved && ids.includes(saved) ? saved : data.default;
      if (!ids.includes(want)) want = ids[0];
      els.voice.value = want;
    } catch (err) {
      els.voice.innerHTML = '<option value="zh-CN-YunxiNeural">雲希（男聲·清朗）</option>';
      if (state.status === 'idle') setStatus('error', '读取音色列表失败，已使用默认音色');
    }
  }

  async function initHealth() {
    try {
      const res = await fetch('/health');
      if (!res.ok) return;
      const data = await res.json();
      if (data && data.max_text_length) {
        state.maxChars = Number(data.max_text_length) || 3000;
        els.text.maxLength = state.maxChars;
        updateCounter();
      }
      if (data && data.preload_ahead != null) {
        preloadAhead = Math.max(0, Math.min(10, Number(data.preload_ahead) || 0));
      }
    } catch (_) { /* 忽略，沿用默认值 */ }
  }

  function init() {
    els.mainBtn.addEventListener('click', handleMainClick);
    els.stopBtn.addEventListener('click', () => stopReading('已停止'));
    els.fileBtn.addEventListener('click', () => els.fileInput.click());
    els.fileInput.addEventListener('change', () => {
      const file = els.fileInput.files && els.fileInput.files[0];
      els.fileInput.value = '';
      if (file) {
        importTxtFile(file).catch(() => setStatus('error', '读取 TXT 文件失败'));
      }
    });
    els.text.addEventListener('input', () => {
      updateCounter();
      if ((state.status === 'idle' || state.status === 'done') && els.status.dataset.kind === 'error') {
        setStatus('idle', IDLE_HINT);
      }
    });
    els.voice.addEventListener('change', handleSettingChange);
    els.speed.addEventListener('change', handleSettingChange);

    els.audio.addEventListener('timeupdate', updateProgress);
    els.audio.addEventListener('loadedmetadata', updateProgress);
    els.audio.addEventListener('error', () => {
      if (!els.audio.getAttribute('src')) return;
      if (state.status !== 'playing' && state.status !== 'paused') return;
      if (state.index >= state.chunks.length) return;
      failChunk(state.index, `第 ${state.index + 1} 段音频播放失败，点击「重试本段」`);
    });
    els.audio.addEventListener('ended', () => {
      if (state.status !== 'playing') return;
      const next = state.index + 1;
      if (next < state.chunks.length) {
        playChunk(next, state.session);
      } else {
        finishReading();
      }
    });

    try {
      const savedSpeed = localStorage.getItem(LS_SPEED);
      if (savedSpeed && Array.from(els.speed.options).some((o) => o.value === savedSpeed)) {
        els.speed.value = savedSpeed;
      }
    } catch (_) { /* ignore */ }

    updateButtons();
    updateCounter();
    updateProgress();
    initHealth();
    state.voicesReady = initVoices();
    connectSayChannel();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
