import { request } from './http.js';

const systemLogs = '/api/admin/system-logs';
const logDate = new Intl.DateTimeFormat('vi-VN', { dateStyle: 'short', timeStyle: 'medium' });
const logCount = new Intl.NumberFormat('vi-VN');
const levelStyles = {
  DEBUG: 'check-unknown', INFO: 'check-pass', SUCCESS: 'check-pass', WARNING: 'check-warning',
  ERROR: 'check-failed', CRITICAL: 'check-failed',
};

function displayTime(time) {
  const timestamp = typeof time === 'number' ? time * 1000 : Date.parse(time);
  return Number.isFinite(timestamp) ? logDate.format(timestamp) : time || '—';
}

async function copyLog(text) {
  if (navigator.clipboard) {
    try {
      await navigator.clipboard.writeText(text);
      return;
    } catch {}
  }
  const active = document.activeElement;
  const temporary = document.createElement('textarea');
  temporary.className = 'visually-hidden';
  temporary.readOnly = true;
  temporary.value = text;
  document.body.append(temporary);
  temporary.select();
  try {
    if (!document.execCommand('copy')) throw new Error('Không thể sao chép. Hãy chọn và sao chép nội dung bản ghi.');
  } finally {
    temporary.remove();
    active?.focus();
  }
}

function setupSystemLogs(panel) {
  const form = panel.querySelector('[data-log-filter]');
  const level = form.elements.level;
  const search = form.elements.q;
  const list = panel.querySelector('[data-log-entries]');
  const rowTemplate = panel.querySelector('[data-log-template]');
  const serious = panel.querySelector('[data-log-serious]');
  const status = panel.querySelector('[data-log-status]');
  const feedback = panel.querySelector('[data-log-feedback]');
  const error = panel.querySelector('[data-log-error]');
  const open = panel.querySelector('[data-log-open]');
  const clear = panel.querySelector('[data-log-clear]');
  const exportLink = panel.querySelector('[data-log-export]');
  const folderNote = panel.querySelector('[data-log-folder-note]');
  let controller;
  let searchTimer;
  let lastEntries;
  let latestError;
  let dismissedError;
  let retentionDays;
  let openSupported = false;
  let canClear = false;
  let actionInProgress = false;

  function indicate(element, message = '') {
    element.textContent = message;
    element.hidden = !message;
  }

  function queryString() {
    const params = new URLSearchParams();
    if (search.value.trim()) params.set('q', search.value.trim());
    if (level.value) params.set('level', level.value);
    return params.size ? `?${params}` : '';
  }

  function updateActions() {
    open.disabled = actionInProgress || !openSupported;
    clear.disabled = actionInProgress || !canClear;
  }

  function renderEntries(entries) {
    const key = JSON.stringify(entries);
    if (key !== lastEntries) {
      lastEntries = key;
      const rows = document.createDocumentFragment();
      for (const entry of entries) {
        const row = rowTemplate.content.cloneNode(true);
        const badge = row.querySelector('[data-log-level]');
        badge.textContent = entry.level;
        badge.classList.add(levelStyles[entry.level] || 'check-unknown');
        const time = row.querySelector('time');
        time.dateTime = entry.time || '';
        time.textContent = displayTime(entry.time);
        row.querySelector('[data-log-source]').textContent = entry.source || '';
        row.querySelector('[data-log-message]').textContent = entry.message;
        row.querySelector('[data-log-copy]').addEventListener('click', async () => {
          try {
            await copyLog([entry.time, entry.level, entry.source, entry.message].filter(Boolean).join(' '));
            indicate(error);
            indicate(feedback, 'Đã sao chép bản ghi.');
          } catch (failure) {
            indicate(feedback);
            indicate(error, failure.message);
          }
        });
        rows.append(row);
      }
      list.replaceChildren(rows);
    }
    const countLabel = entries.length
      ? `Hiển thị ${logCount.format(entries.length)} bản ghi.`
      : queryString() ? 'Không có bản ghi khớp.' : 'Chưa có bản ghi hệ thống.';
    if (status.textContent !== countLabel) status.textContent = countLabel;
  }

  function renderSerious(entry) {
    if (!entry) {
      serious.hidden = true;
      return;
    }
    const key = JSON.stringify(entry);
    if (key !== latestError) {
      latestError = key;
      const label = entry.level === 'CRITICAL' ? 'Lỗi nghiêm trọng' : 'Lỗi hệ thống gần nhất';
      serious.querySelector('[data-log-serious-title]').textContent = `${label} · ${displayTime(entry.time)}`;
      serious.querySelector('[data-log-serious-message]').textContent = entry.message;
    }
    serious.hidden = key === dismissedError;
  }

  async function refresh() {
    controller?.abort();
    controller = new AbortController();
    const { signal } = controller;
    const query = queryString();
    exportLink.href = `${systemLogs}/export${query}`;
    list.setAttribute('aria-busy', 'true');
    const recordsRequest = request(`${systemLogs}${query}`, { signal });
    const recentRequest = query === '?level=serious' ? recordsRequest : request(`${systemLogs}?level=serious&limit=1`, { signal });
    const results = await Promise.allSettled([recordsRequest, recentRequest]);
    if (signal.aborted) return;
    list.removeAttribute('aria-busy');
    const [records, recent] = results;
    if (records.status === 'fulfilled') {
      const data = records.value;
      renderEntries(data.entries);
      if (error.dataset.failedRead) {
        indicate(error);
        delete error.dataset.failedRead;
      }
      canClear = true;
      retentionDays = data.retention_days;
      openSupported = data.open_folder_supported === true;
      folderNote.hidden = openSupported;
    } else {
      error.dataset.failedRead = 'true';
      indicate(error, records.reason.message);
      status.textContent = 'Chưa làm mới được nhật ký.';
    }
    updateActions();
    if (recent.status === 'fulfilled') renderSerious(recent.value.entries[0]);
  }

  async function runAction(action, successMessage) {
    actionInProgress = true;
    updateActions();
    indicate(feedback);
    indicate(error);
    delete error.dataset.failedRead;
    try {
      const result = await request(`${systemLogs}/${action}`, { method: 'POST' });
      indicate(feedback, successMessage(result));
    } catch (failure) {
      indicate(error, failure.message);
    } finally {
      actionInProgress = false;
      updateActions();
    }
  }

  open.addEventListener('click', () => runAction('open-folder', () => 'Đã yêu cầu mở thư mục nhật ký.'));
  clear.addEventListener('click', async () => {
    const age = retentionDays ? ` đã lưu quá ${logCount.format(retentionDays)} ngày` : ' đã lưu trữ';
    if (!confirm(`Xóa các tệp nhật ký${age}?`)) return;
    await runAction('clear-old', ({ deleted }) => deleted
      ? `Đã xóa ${logCount.format(deleted)} tệp nhật ký cũ.` : 'Không có tệp nhật ký cũ cần xóa.');
    refresh();
  });
  serious.querySelector('[data-log-dismiss]').addEventListener('click', () => {
    dismissedError = latestError;
    serious.hidden = true;
  });
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    clearTimeout(searchTimer);
    refresh();
  });
  level.addEventListener('change', () => {
    clearTimeout(searchTimer);
    refresh();
  });
  search.addEventListener('input', () => {
    clearTimeout(searchTimer);
    exportLink.href = `${systemLogs}/export${queryString()}`;
    searchTimer = setTimeout(refresh, 250);
  });
  setInterval(() => {
    if (!document.hidden && !actionInProgress) refresh();
  }, 15000);
  refresh();
}

const panel = document.querySelector('[data-system-logs]');
if (panel) setupSystemLogs(panel);
