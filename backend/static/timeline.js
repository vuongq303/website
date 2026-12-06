import { request } from './http.js';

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

function validateLine(line, duration) {
  if (!Number.isFinite(line.start) || !Number.isFinite(line.end) || line.start < 0 || line.end <= line.start) {
    throw new Error('Mốc kết thúc của mỗi câu phải lớn hơn mốc bắt đầu.');
  }
  if (duration && line.end > duration + 0.001) {
    throw new Error('Mốc thời gian câu thoại vượt quá thời lượng video.');
  }
  if ((line.rate != null && !(line.rate >= 0.5 && line.rate <= 2)) ||
      (line.pitch != null && !(Math.abs(line.pitch) <= 12))) {
    throw new Error('Tốc độ đọc phải từ 0,5 đến 2 và cao độ phải từ −12 đến 12 bán âm.');
  }
}

export function initializeTimeline(root) {
  if (!root?.querySelector('[data-timeline-state]')) return idleTimeline;
  if (controllers.has(root)) return controllers.get(root);

  const initial = JSON.parse(root.querySelector('[data-timeline-state]').content.textContent);
  const elements = {};
  for (const name of ['save-timeline', 'timeline-error', 'segment-list', 'segment-template',
    'timeline-search', 'warning-only', 'timeline-empty', 'timeline-pages', 'page-number']) {
    elements[name] = root.querySelector(`[data-${name}]`);
  }
  const saveButton = elements['save-timeline'];
  const segmentList = elements['segment-list'];
  const search = elements['timeline-search'];
  const eventScope = new AbortController();
  const duration = Number(root.dataset.duration);
  const timelineEndpoint = `/api/jobs/${root.dataset.jobId}/timeline`;
  const speakerNames = new Map(Object.entries(initial.speaker_names));
  let completed = root.dataset.state === 'completed';
  let segments = [];
  let segmentById = new Map();
  let page = 0;
  let pageCount = 1;
  let dirty = false;
  let saveRequest;
  let activePreview;

  function load(data) {
    segments = data.segments;
    segmentById = new Map(segments.map((line) => [String(line.id), line]));
  }

  function message(error = '') {
    const target = elements['timeline-error'];
    target.textContent = error;
    target.hidden = !error;
  }

  function markDirty() {
    if (dirty) return;
    dirty = true;
    saveButton.disabled = false;
    saveButton.textContent = 'Lưu chỉnh sửa';
  }

  function syncTimestamp(row, line) {
    const start = timeLabel(line.start);
    row.querySelector('[data-segment-time]').textContent = `${start} – ${timeLabel(line.end)}`;
    row.querySelector('[data-seek]').setAttribute('aria-label', `Đến vị trí ${start}`);
    row.querySelector('[data-line-field="text"]').setAttribute('aria-label', `Lời thoại gốc từ ${start}`);
    row.querySelector('[data-line-field="translation"]').setAttribute('aria-label', `Bản dịch từ ${start}`);
  }

  function fillSegment(row, line) {
    row.dataset.segmentRow = String(line.id);
    for (const field of row.querySelectorAll('[data-line-field]')) {
      const key = field.dataset.lineField;
      field.value = line[key] ?? ({ rate: 1, pitch: 0 }[key] ?? '');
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
  }

  function renderPage() {
    activePreview?.abort();
    const query = search.value.trim().toLocaleLowerCase('vi');
    const warnings = elements['warning-only'].checked;
    const matching = segments.filter((line) => {
      if (warnings && !line.warning) return false;
      return !query || [line.text, line.translation, speakerNames.get(line.speaker), line.speaker]
        .some((part) => String(part ?? '').toLocaleLowerCase('vi').includes(query));
    });
    pageCount = Math.max(1, Math.ceil(matching.length / PAGE_SIZE));
    page = Math.max(0, Math.min(page, pageCount - 1));
    const fragment = document.createDocumentFragment();
    for (const line of matching.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE)) {
      const row = elements['segment-template'].content.firstElementChild.cloneNode(true);
      fillSegment(row, line);
      fragment.append(row);
    }
    segmentList.replaceChildren(fragment);
    elements['timeline-empty'].hidden = matching.length > 0;
    elements['timeline-pages'].hidden = pageCount < 2;
    elements['page-number'].textContent = `Trang ${page + 1} / ${pageCount}`;
    root.querySelector('[data-page-step="-1"]').disabled = page === 0;
    root.querySelector('[data-page-step="1"]').disabled = page >= pageCount - 1;
  }

  function save() {
    if (saveRequest) return saveRequest;
    if (!dirty) return Promise.resolve();
    const controls = Array.from(root.querySelectorAll('button, input, textarea, select')).filter((control) => !control.disabled);
    controls.forEach((control) => { control.disabled = true; });
    saveButton.textContent = 'Đang lưu';
    message();
    saveRequest = (async () => {
      segments.forEach((line) => validateLine(line, duration));
      const result = await request(timelineEndpoint, {
        method: 'PUT',
        body: { segments },
        signal: eventScope.signal,
      });
      load(result);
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
    });
    return saveRequest;
  }

  async function audition(row, line, button) {
    activePreview?.abort();
    const controller = new AbortController();
    activePreview = controller;
    const audio = row.querySelector('[data-voice-audio]');
    for (const other of root.querySelectorAll('[data-voice-audio]')) other.pause();
    message();
    button.disabled = true;
    button.textContent = 'Đang tạo giọng…';
    audio.hidden = true;
    try {
      const text = (line.translation || '').trim();
      if (!text) throw new Error('Hãy nhập bản dịch trước khi nghe thử.');
      if (Array.from(text).length > 500) throw new Error('Bản nghe thử hỗ trợ tối đa 500 ký tự mỗi câu.');
      if ((line.rate != null && !(line.rate >= 0.5 && line.rate <= 2)) ||
          (line.pitch != null && !(Math.abs(line.pitch) <= 12))) {
        throw new Error('Hãy kiểm tra tốc độ đọc và cao độ.');
      }
      const task = await request(`/api/jobs/${root.dataset.jobId}/voices/preview`, {
        method: 'POST',
        body: { segment_id: line.id, text, rate: line.rate ?? undefined, pitch: line.pitch ?? undefined },
        signal: controller.signal,
      });
      if (!/^[a-f0-9]{32}$/.test(task.id)) throw new Error('Máy chủ trả về mã nghe thử không hợp lệ.');
      const statusPath = `/api/voices/preview/${task.id}`;
      for (let count = 0; count < 120; count += 1) {
        await wait(1500, controller.signal);
        const status = await request(statusPath, { signal: controller.signal });
        if (status.status === 'failed') throw new Error(status.error || 'Tạo giọng nghe thử thất bại.');
        if (status.status === 'ready') {
          audio.src = `${statusPath}/audio`;
          audio.hidden = false;
          audio.play().catch(() => {});
          return;
        }
      }
      throw new Error('Bản nghe thử vẫn đang chờ. Hãy thử lại sau.');
    } catch (error) {
      if (error.name !== 'AbortError') message(error.message);
    } finally {
      if (activePreview === controller) activePreview = null;
      button.disabled = Boolean(saveRequest);
      button.textContent = 'Nghe thử giọng';
    }
  }

  const listening = { signal: eventScope.signal };
  root.addEventListener('input', (event) => {
    const control = event.target;
    if (control.matches('[data-timeline-search], [data-warning-only]')) {
      page = 0;
      renderPage();
      return;
    }
    const field = control.dataset.lineField;
    if (!field) return;
    const row = control.closest('[data-segment-row]');
    const line = segmentById.get(row.dataset.segmentRow);
    line[field] = control.type === 'number' ? control.valueAsNumber : control.value;
    if (field === 'start' || field === 'end') syncTimestamp(row, line);
    markDirty();
  }, listening);

  root.addEventListener('click', (event) => {
    const button = event.target.closest('button');
    if (!button || button.disabled || saveRequest) return;
    if (button === saveButton) {
      save().catch(() => {});
    } else if ('pageStep' in button.dataset) {
      page += Number(button.dataset.pageStep);
      renderPage();
      elements['timeline-pages'].querySelector('button:not([disabled])')?.focus();
    } else {
      const row = button.closest('[data-segment-row]');
      if (!row) return;
      const line = segmentById.get(row.dataset.segmentRow);
      if ('seek' in button.dataset && Number.isFinite(line.start)) {
        const video = document.querySelector('[data-source-video]');
        if (video) {
          video.currentTime = line.start;
          video.scrollIntoView({ block: 'center' });
        }
      } else if ('segmentMore' in button.dataset) {
        const extra = row.querySelector('[data-segment-extra]');
        extra.hidden = !extra.hidden;
        button.setAttribute('aria-expanded', String(!extra.hidden));
        button.textContent = extra.hidden ? 'Chỉnh thời gian' : 'Thu gọn';
      } else if ('voicePreview' in button.dataset) {
        audition(row, line, button);
      }
    }
  }, listening);

  load(initial);
  for (const row of segmentList.children) fillSegment(row, segmentById.get(row.dataset.segmentRow));

  const controller = {
    save,
    isDirty: () => dirty,
    destroy() {
      activePreview?.abort();
      eventScope.abort();
      controllers.delete(root);
    },
  };
  controllers.set(root, controller);
  return controller;
}
