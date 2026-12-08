import { request, RequestError } from './http.js';
import { createVoicePicker } from './voice_picker.js';

const PAGE_SIZE = 40;
const controllers = new WeakMap();
const idleTimeline = { save: async () => {}, isDirty: () => false, destroy: () => {} };

function timeLabel(seconds) {
  if (!Number.isFinite(seconds)) return '—';
  const milliseconds = Math.round(seconds * 1000);
  const hours = Math.floor(milliseconds / 3600000);
  const minutes = Math.floor(milliseconds / 60000) % 60;
  const remainder = (milliseconds % 60000 / 1000).toFixed(3).padStart(6, '0');
  return [hours, minutes, remainder].map((part) => String(part).padStart(2, '0')).join(':');
}

function wait(milliseconds, signal) {
  return new Promise((resolve, reject) => {
    signal.throwIfAborted();
    const cancel = () => {
      clearTimeout(timer);
      reject(signal.reason);
    };
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', cancel);
      resolve();
    }, milliseconds);
    signal.addEventListener('abort', cancel, { once: true });
  });
}

const voiceStates = {
  submitting: ['Đang gửi yêu cầu', 'check-unknown'],
  queued: ['Đang chờ', 'check-unknown'],
  processing: ['Đang xử lý', 'check-warning'],
  completed: ['Hoàn tất', 'check-pass'],
  failed: ['Thất bại', 'check-failed'],
  cancelled: ['Đã hủy', 'check-unknown'],
};
const activeVoiceStates = new Set(['queued', 'processing']);
const retryVoiceStates = new Set(['failed', 'cancelled']);
const terminalVoiceStates = new Set(['completed', ...retryVoiceStates]);
const VOICE_POLL_START = 600;
const VOICE_POLL_MAX = 8000;
let lastVoiceStatus = Promise.resolve();

function voiceTaskPath(id) {
  if (typeof id !== 'string' || !/^[a-f0-9]{32}$/.test(id)) {
    throw new Error('Máy chủ trả về mã tác vụ giọng nói không hợp lệ.');
  }
  return `/api/voices/preview/${id}`;
}

function taskSnapshot(task) {
  const status = task.status === 'ready' ? 'completed' : task.status;
  if (!activeVoiceStates.has(status) && !terminalVoiceStates.has(status)) {
    throw new Error('Máy chủ trả về trạng thái giọng nói không hợp lệ.');
  }
  return { ...task, status };
}

function readVoiceStatus(path, signal) {
  // An installation and a preview can share the page. Serialize their status checks.
  return new Promise((resolve, reject) => {
    signal.throwIfAborted();
    const abort = () => reject(signal.reason);
    signal.addEventListener('abort', abort, { once: true });
    lastVoiceStatus = lastVoiceStatus.then(() => {
      signal.throwIfAborted();
      return request(path, { signal: AbortSignal.any([signal, AbortSignal.timeout(10000)]) });
    }).then(resolve, reject).finally(() => signal.removeEventListener('abort', abort));
  });
}

async function awaitVoiceTask(task, signal, onUpdate) {
  let current = taskSnapshot(task);
  if (!activeVoiceStates.has(current.status)) return current;
  const path = voiceTaskPath(task.id);
  let delay = VOICE_POLL_START;
  onUpdate(current);
  while (activeVoiceStates.has(current.status)) {
    await wait(delay, signal);
    let next;
    try {
      next = taskSnapshot(await readVoiceStatus(path, signal));
      signal.throwIfAborted();
    } catch (error) {
      if (signal.aborted) throw error;
      if (!(error instanceof RequestError)) throw new Error('Máy chủ trả về dữ liệu giọng nói không hợp lệ.');
      if (error.status && error.status < 500 && error.status !== 429) throw error;
      next = { ...current, message: 'Tạm thời chưa đọc được tiến trình. Đang kết nối lại.' };
      delay = Math.max(delay, 1500);
    }
    if (activeVoiceStates.has(next.status) && (next.status !== current.status || next.message !== current.message)) {
      onUpdate(next);
    }
    delay = next.status === current.status ? Math.min(delay * 2, VOICE_POLL_MAX) : VOICE_POLL_START;
    current = next;
  }
  return current;
}

function taskMessage(task) {
  return task.error || task.message || ({
    queued: 'Máy chủ đã nhận tác vụ và đang chờ worker.',
    processing: 'Đang tạo âm thanh trên máy chủ.',
    cancelled: 'Máy chủ đã hủy tác vụ.',
    failed: 'Không tạo được âm thanh. Bạn có thể thử lại.',
  })[task.status] || '';
}

function audioUrl(taskId, url) {
  if (typeof url !== 'string' || !url) return null;
  const expected = new URL(`${voiceTaskPath(taskId)}/audio`, location.href);
  try {
    const target = new URL(url, location.href);
    return target.origin === expected.origin && target.pathname === expected.pathname ? target.href : null;
  } catch {
    return null;
  }
}

function validateSpeech(line) {
  if ((line.rate != null && !(line.rate >= 0.5 && line.rate <= 2)) ||
      (line.pitch != null && !(Math.abs(line.pitch) <= 12))) {
    throw new Error('Tốc độ đọc phải từ 0,5 đến 2 và cao độ phải từ −12 đến 12 bán âm.');
  }
  if (line.volume != null && !(line.volume >= 0 && line.volume <= 2)) {
    throw new Error('Âm lượng của mỗi đoạn phải từ 0% đến 200%.');
  }
}

function validateLine(line, duration) {
  if (!Number.isFinite(line.start) || !Number.isFinite(line.end) || line.start < 0 || line.end <= line.start) {
    throw new Error('Mốc kết thúc của mỗi câu phải lớn hơn mốc bắt đầu.');
  }
  if (duration && line.end > duration + 0.001) {
    throw new Error('Mốc thời gian câu thoại vượt quá thời lượng video.');
  }
  validateSpeech(line);
}

export function initializeTimeline(root, memory = {}) {
  if (!root?.querySelector('[data-timeline-state]')) return idleTimeline;
  if (controllers.has(root)) return controllers.get(root);

  const initial = JSON.parse(root.querySelector('[data-timeline-state]').content.textContent);
  const elements = {};
  for (const name of ['save-timeline', 'timeline-error', 'segment-list', 'segment-template', 'timeline-search',
    'warning-only', 'timeline-empty', 'timeline-pages', 'page-number', 'voice-status', 'batch-voice',
    'project-voice', 'selection-count', 'select-page', 'active-voice', 'active-voice-message']) {
    elements[name] = root.querySelector(`[data-${name}]`);
  }
  const saveButton = elements['save-timeline'];
  const segmentList = elements['segment-list'];
  const eventScope = new AbortController();
  const duration = Number(root.dataset.duration);
  const jobEndpoint = `/api/jobs/${root.dataset.jobId}`;
  const timelineEndpoint = `${jobEndpoint}/timeline`;
  const speakerNames = new Map(Object.entries(initial.speaker_names));
  const catalog = new Map((initial.voices || []).map((voice) => [voice.id, voice]));
  const chooseVoice = createVoicePicker(root, catalog, eventScope.signal);
  const selected = memory.selected || new Set();
  const expanded = memory.expanded || new Set();
  const audioResults = memory.audioResults || new Map();
  let completed = root.dataset.state === 'completed';
  let segments = initial.segments;
  let segmentById = new Map(segments.map((line) => [String(line.id), line]));
  let totalSegments = initial.total_segments ?? segments.length;
  let allSegmentsLoaded = totalSegments <= PAGE_SIZE;
  const edited = new Set();
  let pendingSegments;
  let matchCache;
  let searchTimer;
  let projectVoice = initial.voice ?? null;
  let page = 0;
  let pageCount = 1;
  let dirty = false;
  let saveRequest;
  let choosing = false;
  let audioRequest;

  function loadSegments() {
    if (allSegmentsLoaded) return Promise.resolve();
    if (!pendingSegments) {
      pendingSegments = request(timelineEndpoint, { signal: eventScope.signal }).then((result) => {
        if (!Array.isArray(result.segments)) throw new Error('Dữ liệu dòng thời gian không hợp lệ.');
        segments = result.segments.map((line) => {
          const id = String(line.id);
          return edited.has(id) ? segmentById.get(id) : line;
        });
        segmentById = new Map(segments.map((line) => [String(line.id), line]));
        totalSegments = segments.length;
        allSegmentsLoaded = true;
        matchCache = null;
      }).catch((failure) => {
        if (failure.name === 'AbortError') throw failure;
        throw new Error('Không thể tải thêm lời thoại. Hãy thử lại.');
      }).finally(() => { pendingSegments = null; });
    }
    return pendingSegments;
  }

  function message(error = '') {
    const target = elements['timeline-error'];
    target.textContent = error;
    target.hidden = !error;
  }

  function voiceStatus(text = '') {
    const target = elements['voice-status'];
    target.textContent = text;
    target.hidden = !text;
  }

  function markDirty() {
    if (dirty) return;
    dirty = true;
    saveButton.disabled = false;
    saveButton.textContent = 'Lưu chỉnh sửa';
  }

  function showSelection() {
    const count = elements['selection-count'];
    count.textContent = `Đã chọn ${selected.size} đoạn`;
    count.hidden = !selected.size;
    elements['batch-voice'].disabled = !selected.size || choosing;
    const checks = [...segmentList.querySelectorAll('[data-segment-select]')];
    elements['select-page'].disabled = !checks.length;
    elements['select-page'].textContent = checks.length && checks.every((check) => check.checked)
      ? 'Bỏ chọn trang này' : 'Chọn trang này';
  }

  function syncTimestamp(row, line) {
    const start = timeLabel(line.start);
    row.querySelector('[data-segment-time]').textContent = `${start} – ${timeLabel(line.end)}`;
    row.querySelector('[data-seek]').setAttribute('aria-label', `Đến vị trí ${start}`);
    row.querySelector('[data-segment-select]').setAttribute('aria-label', `Chọn câu từ ${start}`);
    row.querySelector('[data-line-field="text"]').setAttribute('aria-label', `Lời thoại gốc từ ${start}`);
    row.querySelector('[data-line-field="translation"]').setAttribute('aria-label', `Bản dịch từ ${start}`);
  }

  function emotionOptions(line) {
    const voice = catalog.get(line.voice || projectVoice);
    return voice?.available ? voice.emotion_options || [] : [];
  }

  function voiceSettings(line) {
    return {
      voice: line.voice || null,
      project_voice: projectVoice,
      rate: line.rate ?? undefined,
      pitch: line.pitch ?? undefined,
      volume: line.volume ?? undefined,
      emotion: line.emotion || null,
    };
  }

  function fingerprint(line) {
    return JSON.stringify([line.translation, line.start, line.end, voiceSettings(line)]);
  }

  function showLineVoice(row, line) {
    const button = row.querySelector('[data-line-voice]');
    button.textContent = line.voice ? catalog.get(line.voice)?.name || 'Giọng chưa sẵn sàng' : 'Theo mặc định của video';
    const emotion = row.querySelector('[data-emotion-control]');
    const choices = emotionOptions(line);
    const select = emotion.querySelector('select');
    select.replaceChildren(new Option('Mặc định', ''), ...choices.map((choice) => new Option(choice.label, choice.id)));
    select.value = choices.some((choice) => choice.id === line.emotion) ? line.emotion : '';
    emotion.hidden = choices.length === 0;
  }

  function setExpanded(row, id, open) {
    if (open) expanded.add(id);
    else expanded.delete(id);
    row.querySelector('[data-segment-extra]').hidden = !open;
    const control = row.querySelector('[data-segment-more]');
    control.setAttribute('aria-expanded', String(open));
    control.textContent = open ? 'Thu gọn' : 'Thời gian và giọng nói';
  }

  function showAudio(row, line) {
    const id = String(line.id);
    const current = audioRequest?.id === id ? audioRequest : null;
    const preview = row.querySelector('[data-voice-preview]');
    const regenerate = row.querySelector('[data-voice-regenerate]');
    const cancel = row.querySelector('[data-voice-cancel]');
    const retry = row.querySelector('[data-voice-retry]');
    preview.disabled = regenerate.disabled = Boolean(audioRequest);
    preview.textContent = current?.kind === 'preview' ? 'Đang nghe thử…' : 'Nghe thử giọng';
    regenerate.textContent = current?.kind === 'regenerate' ? 'Đang tạo lại giọng…' : 'Tạo lại giọng đoạn này';
    const saved = audioResults.get(id);
    const result = saved?.fingerprint === fingerprint(line) ? saved : null;
    const shown = current || result;
    const status = row.querySelector('[data-line-voice-result]');
    status.hidden = !shown;
    if (shown) {
      const [label, style] = voiceStates[shown.status];
      const badge = status.querySelector('[data-voice-task-state]');
      badge.className = `check-badge ${style}`;
      if (badge.textContent !== label) badge.textContent = label;
      const message = status.querySelector('[data-voice-task-message]');
      const text = shown.cancelling ? 'Đang gửi yêu cầu hủy.' : taskMessage(shown);
      if (message.textContent !== text) message.textContent = text;
      status.dataset.state = shown.status;
    } else {
      delete status.dataset.state;
    }
    cancel.hidden = !current?.taskId || !activeVoiceStates.has(current?.status);
    cancel.disabled = Boolean(current?.cancelling);
    retry.hidden = Boolean(audioRequest) || !result?.taskId || !retryVoiceStates.has(result.status);
    const audio = row.querySelector('[data-voice-audio]');
    audio.hidden = Boolean(current) || result?.status !== 'completed' || !result.url;
    if (!audio.hidden) {
      if (audio.src !== result.url) audio.src = result.url;
    } else if (audio.hasAttribute('src')) {
      audio.pause();
      audio.removeAttribute('src');
    }
  }

  function showAudioProgress(all = false) {
    const banner = elements['active-voice'];
    const visible = visibleRows();
    const current = audioRequest;
    for (const [row, line] of visible) {
      if (all || row.dataset.segmentRow === current?.id) showAudio(row, line);
    }
    banner.hidden = !current || visible.some(([row]) => row.dataset.segmentRow === current.id
      && expanded.has(current.id));
    if (!banner.hidden) {
      const message = elements['active-voice-message'];
      const text = current.cancelling ? 'Đang gửi yêu cầu hủy tác vụ giọng nói.' : taskMessage(current);
      if (message.textContent !== text) message.textContent = text;
      const cancel = banner.querySelector('[data-voice-cancel]');
      cancel.hidden = !current.taskId || !activeVoiceStates.has(current.status);
      cancel.disabled = current.cancelling;
    }
  }

  function visibleRows() {
    return Array.from(segmentList.children, (row) => [row, segmentById.get(row.dataset.segmentRow)]);
  }

  function fillSegment(row, line) {
    const id = String(line.id);
    row.dataset.segmentRow = id;
    row.querySelector('[data-segment-select]').checked = selected.has(id);
    for (const field of row.querySelectorAll('[data-line-field]')) {
      const key = field.dataset.lineField;
      field.value = key === 'volume' ? Math.round((line.volume ?? 1) * 100000) / 1000
        : line[key] ?? ({ rate: 1, pitch: 0 }[key] ?? '');
    }
    syncTimestamp(row, line);
    const badge = row.querySelector('[data-speaker-label]');
    badge.textContent = speakerNames.get(line.speaker) || line.speaker || '';
    badge.hidden = !line.speaker;
    const spoken = row.querySelector('[data-spoken]');
    const wasShortened = completed && line.spoken_translation && line.spoken_translation !== line.translation;
    spoken.hidden = !wasShortened;
    spoken.textContent = wasShortened ? `Đã đọc: ${line.spoken_translation}` : '';
    const warning = row.querySelector('[data-segment-warning]');
    warning.hidden = !line.warning;
    warning.textContent = line.warning || '';
    const chip = row.querySelector('[data-warning-chip]');
    chip.hidden = !line.warning;
    chip.title = line.warning || '';
    showLineVoice(row, line);
    setExpanded(row, id, expanded.has(id));
    showAudio(row, line);
  }

  function renderPage() {
    const query = elements['timeline-search'].value.trim().toLocaleLowerCase('vi');
    const warnings = elements['warning-only'].checked;
    let matching = segments;
    if (query || warnings) {
      if (!matchCache || matchCache.query !== query || matchCache.warnings !== warnings) {
        matching = segments.filter((line) => {
          if (warnings && !line.warning) return false;
          return !query || [line.text, line.translation, speakerNames.get(line.speaker), line.speaker]
            .some((part) => String(part ?? '').toLocaleLowerCase('vi').includes(query));
        });
        matchCache = { query, warnings, matching };
      } else {
        matching = matchCache.matching;
      }
    }
    const matches = allSegmentsLoaded ? matching.length : totalSegments;
    pageCount = Math.max(1, Math.ceil(matches / PAGE_SIZE));
    page = Math.max(0, Math.min(page, pageCount - 1));
    const fragment = document.createDocumentFragment();
    for (const line of matching.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE)) {
      const row = elements['segment-template'].content.firstElementChild.cloneNode(true);
      fillSegment(row, line);
      fragment.append(row);
    }
    segmentList.replaceChildren(fragment);
    elements['timeline-empty'].hidden = matches > 0;
    elements['timeline-pages'].hidden = pageCount < 2;
    elements['page-number'].textContent = `Trang ${page + 1} / ${pageCount}`;
    root.querySelector('[data-page-step="-1"]').disabled = page === 0;
    root.querySelector('[data-page-step="1"]').disabled = page >= pageCount - 1;
    elements['project-voice'].textContent = projectVoice ? catalog.get(projectVoice)?.name || 'Giọng chưa sẵn sàng'
      : 'Tự động theo lời thoại gốc';
    showSelection();
    if (audioRequest) showAudioProgress();
  }

  async function updatePage(nextPage) {
    try {
      if (nextPage > 0 || elements['timeline-search'].value.trim() || elements['warning-only'].checked) {
        await loadSegments();
      }
      if (eventScope.signal.aborted) return;
      page = nextPage;
      renderPage();
    } catch (error) {
      if (error.name !== 'AbortError') message(error.message);
    }
  }

  function save() {
    if (choosing) return Promise.reject(new Error('Đang chuẩn bị giọng vừa chọn. Hãy thử lại sau.'));
    if (saveRequest) return saveRequest;
    if (!dirty) return Promise.resolve();
    const controls = Array.from(root.querySelectorAll('button, input, textarea, select')).filter((control) => !control.disabled && !control.matches('[data-voice-cancel]'));
    controls.forEach((control) => { control.disabled = true; });
    saveButton.textContent = 'Đang lưu';
    message();
    saveRequest = (async () => {
      await loadSegments();
      segments.forEach((line) => validateLine(line, duration));
      const result = await request(timelineEndpoint, {
        method: 'PUT',
        body: { segments, voice: projectVoice },
        signal: eventScope.signal,
      });
      segments = result.segments;
      segmentById = new Map(segments.map((line) => [String(line.id), line]));
      projectVoice = result.voice ?? null;
      totalSegments = segments.length;
      edited.clear();
      matchCache = null;
      completed = false;
      dirty = false;
      renderPage();
      root.dispatchEvent(new CustomEvent('timeline:saved', { bubbles: true }));
    })().catch((error) => {
      if (error.name !== 'AbortError') message(error.message);
      throw error;
    }).finally(() => {
      controls.forEach((control) => { if (control.isConnected) control.disabled = false; });
      saveButton.disabled = !dirty;
      saveButton.textContent = dirty ? 'Lưu chỉnh sửa' : 'Đã lưu';
      saveRequest = null;
      showSelection();
    });
    return saveRequest;
  }

  async function selectVoice(kind, ids) {
    if (choosing || audioRequest?.kind === 'regenerate') return;
    choosing = true;
    saveButton.disabled = true;
    message();
    try {
      const choice = await chooseVoice({
        heading: { default: 'Giọng mặc định của video', line: 'Giọng cho đoạn này', batch: 'Giọng cho các đoạn đã chọn' }[kind],
        automaticLabel: kind === 'default' ? 'Tự động theo lời thoại gốc' : 'Theo mặc định của video',
        selected: kind === 'default' ? projectVoice : (kind === 'line' ? segmentById.get(ids[0]).voice : null),
      });
      if (choice === undefined) return;
      if (choice !== null && !catalog.get(choice)?.available) {
        voiceStatus(`Đang chuẩn bị tải giọng ${catalog.get(choice)?.name || ''}.`);
        const task = await request('/api/voices/install', {
          method: 'POST', body: { voice: choice }, signal: eventScope.signal,
        });
        const result = await awaitVoiceTask(task, eventScope.signal, (state) => voiceStatus(taskMessage(state)));
        if (result.status !== 'completed') throw new Error(taskMessage(result));
        const state = await request('/api/voices?catalog=true', { signal: eventScope.signal });
        catalog.clear();
        for (const voice of state.voices) catalog.set(voice.id, voice);
        if (!catalog.get(choice)?.available) throw new Error('Giọng đã tải chưa sẵn sàng trên máy chủ.');
      }
      if (kind === 'default') await loadSegments();
      const targets = kind === 'default' ? segments.filter((line) => !line.voice) : ids.map((id) => segmentById.get(id));
      if (kind === 'default') projectVoice = choice;
      for (const line of targets) {
        if (kind !== 'default') line.voice = choice;
        if (!emotionOptions(line).some((option) => option.id === line.emotion)) line.emotion = null;
        const id = String(line.id);
        edited.add(id);
        audioResults.delete(id);
      }
      markDirty();
      renderPage();
      if (kind === 'line') {
        const row = [...segmentList.children].find((item) => item.dataset.segmentRow === ids[0]);
        row?.querySelector('[data-line-voice]')?.focus();
      }
      voiceStatus();
    } catch (error) {
      if (error.name !== 'AbortError') message(error.message);
      voiceStatus();
    } finally {
      choosing = false;
      saveButton.disabled = !dirty;
      showSelection();
      root.dispatchEvent(new CustomEvent('timeline:idle', { bubbles: true }));
    }
  }

  function rememberAudio(operation, snapshot) {
    const line = segmentById.get(operation.id);
    if (!line || fingerprint(line) !== operation.fingerprint) return;
    const completed = snapshot.status === 'completed';
    const url = completed ? audioUrl(operation.taskId, snapshot.url) : null;
    const detail = completed
      ? (!url ? 'Tác vụ đã hoàn tất nhưng chưa có tệp âm thanh.'
        : operation.kind === 'regenerate' ? 'Đã tạo lại âm thanh đoạn này.' : 'Giọng nghe thử đã sẵn sàng.')
      : taskMessage(snapshot);
    audioResults.set(operation.id, {
      status: snapshot.status, message: detail, url, kind: operation.kind,
      taskId: operation.taskId, fingerprint: operation.fingerprint,
    });
  }

  async function cancelAudio() {
    const operation = audioRequest;
    if (!operation?.taskId || operation.cancelling || !activeVoiceStates.has(operation.status)) return;
    operation.cancelling = true;
    showAudioProgress();
    try {
      const result = taskSnapshot(await request(`${voiceTaskPath(operation.taskId)}/cancel`, {
        method: 'POST', signal: eventScope.signal,
      }));
      if (audioRequest !== operation) return;
      if (terminalVoiceStates.has(result.status)) {
        operation.terminal = result;
        operation.poll.abort();
      }
    } catch (error) {
      if (audioRequest === operation && error.name !== 'AbortError' && error.status !== 409) message(error.message);
    } finally {
      operation.cancelling = false;
      if (audioRequest === operation) showAudioProgress();
    }
  }

  async function startAudio(id, kind, previous = null) {
    if (audioRequest || choosing) return;
    const operation = {
      id, kind, status: 'submitting', poll: new AbortController(),
      message: kind === 'regenerate' ? 'Đang chuẩn bị tạo lại âm thanh đoạn này.' : 'Đang gửi yêu cầu nghe thử.',
    };
    audioResults.delete(id);
    audioRequest = operation;
    const signal = AbortSignal.any([eventScope.signal, operation.poll.signal]);
    for (const player of root.querySelectorAll('[data-voice-audio]')) player.pause();
    showAudioProgress(true);
    message();
    try {
      let task;
      if (previous) {
        operation.fingerprint = previous.fingerprint;
        task = await request(`${voiceTaskPath(previous.taskId)}/retry`, { method: 'POST', signal });
      } else {
        if (kind === 'regenerate') await save();
        const line = segmentById.get(id);
        const text = (line.translation || '').trim();
        if (!text) throw new Error('Hãy nhập bản dịch cho đoạn này.');
        if (kind === 'preview' && Array.from(text).length > 500) {
          throw new Error('Bản nghe thử hỗ trợ tối đa 500 ký tự mỗi câu.');
        }
        validateSpeech(line);
        operation.fingerprint = fingerprint(line);
        task = await request(`${jobEndpoint}/voices/${kind}`, {
          method: 'POST',
          body: kind === 'regenerate' ? { segment_id: line.id } : { segment_id: line.id, text, ...voiceSettings(line) },
          signal,
        });
      }
      voiceTaskPath(task.id);
      operation.taskId = task.id;
      const result = await awaitVoiceTask(task, signal, (snapshot) => {
        operation.status = snapshot.status;
        operation.message = taskMessage(snapshot);
        showAudioProgress();
      });
      rememberAudio(operation, result);
    } catch (error) {
      if (operation.terminal) rememberAudio(operation, operation.terminal);
      else if (error.name !== 'AbortError') {
        if (previous && !operation.taskId) audioResults.set(id, previous);
        message(error.message);
      }
    } finally {
      audioRequest = null;
      showAudioProgress(true);
      if (kind === 'preview' && audioResults.get(id)?.status === 'completed') {
        const row = visibleRows().find(([item]) => item.dataset.segmentRow === id)?.[0];
        const player = row?.querySelector('[data-voice-audio]');
        if (player && !player.hidden) player.play().catch(() => {});
      }
      root.dispatchEvent(new CustomEvent('timeline:idle', { bubbles: true }));
    }
  }

  const listening = { signal: eventScope.signal };
  root.addEventListener('input', (event) => {
    const control = event.target;
    if (control.matches('[data-timeline-search], [data-warning-only]')) {
      clearTimeout(searchTimer);
      if (control === elements['timeline-search']) searchTimer = setTimeout(() => updatePage(0), 125);
      else updatePage(0);
      return;
    }
    const row = control.closest('[data-segment-row]');
    if (!row) return;
    const id = row.dataset.segmentRow;
    if (control.matches('[data-segment-select]')) {
      if (control.checked) selected.add(id);
      else selected.delete(id);
      showSelection();
      return;
    }
    const field = control.dataset.lineField;
    if (!field) return;
    const line = segmentById.get(id);
    let value = control.type === 'number' ? control.valueAsNumber : control.value;
    if (field === 'volume') value /= 100;
    if (field === 'emotion') value ||= null;
    line[field] = value;
    edited.add(id);
    if (field === 'text' || field === 'translation') matchCache = null;
    audioResults.delete(id);
    showAudio(row, line);
    if (field === 'start' || field === 'end') syncTimestamp(row, line);
    markDirty();
  }, listening);

  root.addEventListener('click', (event) => {
    const button = event.target.closest('button');
    if (!button || button.disabled) return;
    if ('voiceCancel' in button.dataset) {
      cancelAudio();
      return;
    }
    if (saveRequest) return;
    if (button === saveButton) {
      save().catch(() => {});
    } else if ('projectVoice' in button.dataset) {
      selectVoice('default', []);
    } else if ('batchVoice' in button.dataset) {
      selectVoice('batch', [...selected]);
    } else if ('selectPage' in button.dataset) {
      const checks = [...segmentList.querySelectorAll('[data-segment-select]')];
      const checkPage = checks.some((check) => !check.checked);
      for (const check of checks) {
        check.checked = checkPage;
        check.dispatchEvent(new Event('input', { bubbles: true }));
      }
    } else if ('pageStep' in button.dataset) {
      updatePage(page + Number(button.dataset.pageStep)).then(() => {
        elements['timeline-pages'].querySelector('button:not([disabled])')?.focus();
      });
    } else {
      const row = button.closest('[data-segment-row]');
      if (!row) return;
      const id = row.dataset.segmentRow;
      const line = segmentById.get(id);
      if ('seek' in button.dataset && Number.isFinite(line.start)) {
        const video = document.querySelector('[data-source-video]');
        if (video) {
          video.currentTime = line.start;
          video.scrollIntoView({ block: 'center' });
        }
      } else if ('segmentMore' in button.dataset) {
        setExpanded(row, id, row.querySelector('[data-segment-extra]').hidden);
        if (audioRequest) showAudioProgress();
      } else if ('lineVoice' in button.dataset) {
        selectVoice('line', [id]);
      } else if ('voicePreview' in button.dataset) {
        startAudio(id, 'preview');
      } else if ('voiceRegenerate' in button.dataset) {
        startAudio(id, 'regenerate');
      } else if ('voiceRetry' in button.dataset) {
        const previous = audioResults.get(id);
        if (previous?.fingerprint === fingerprint(line) && previous.taskId && retryVoiceStates.has(previous.status)) {
          startAudio(id, previous.kind, previous);
        }
      }
    }
  }, listening);

  for (const [row, line] of visibleRows()) fillSegment(row, line);
  showSelection();

  const controller = {
    save,
    isDirty: () => dirty || choosing || Boolean(audioRequest),
    destroy() {
      clearTimeout(searchTimer);
      eventScope.abort();
      controllers.delete(root);
    },
  };
  controllers.set(root, controller);
  return controller;
}
