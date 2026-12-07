const date = new Intl.DateTimeFormat('vi-VN', { dateStyle: 'short', timeStyle: 'short' });

export function formatLocalTime(raw) {
  const stamp = /^\d{10}(?:\.\d+)?$/.test(raw) ? Number(raw) * 1000 : Date.parse(raw);
  return Number.isFinite(stamp) ? date.format(stamp) : raw || '—';
}

function localizeTimes(root) {
  for (const time of root.querySelectorAll('[data-local-time]')) {
    time.textContent = formatLocalTime(time.getAttribute('datetime'));
  }
}

localizeTimes(document);
document.addEventListener('htmx:afterSwap', (event) => localizeTimes(event.target));

function preference() {
  try { return localStorage.getItem('vietdub-theme') || 'dark'; }
  catch { return document.documentElement.dataset.theme || 'dark'; }
}

function theme(value) {
  const light = value === 'light' || (value === 'system' && matchMedia('(prefers-color-scheme: light)').matches);
  document.documentElement.dataset.theme = light ? 'light' : 'dark';
  const field = document.querySelector('[data-theme-setting]');
  if (field) field.value = value;
  document.querySelector('[data-theme-toggle]')?.setAttribute('aria-pressed', String(light));
}

function saveTheme(value) {
  try { localStorage.setItem('vietdub-theme', value); } catch {}
  theme(value);
}

theme(preference());
document.querySelector('[data-theme-setting]')?.addEventListener('change', (event) => saveTheme(event.target.value));
document.querySelector('[data-theme-toggle]')?.addEventListener('click', () => {
  saveTheme(document.documentElement.dataset.theme === 'light' ? 'dark' : 'light');
});
matchMedia('(prefers-color-scheme: light)').addEventListener('change', () => {
  if (preference() === 'system') theme('system');
});

export function eventFeed(path, name, onEvent, notice) {
  const source = new EventSource(path);
  const retryMessage = notice?.textContent;
  let invalidEvent = false;
  source.addEventListener(name, (event) => {
    try {
      onEvent(JSON.parse(event.data));
      invalidEvent = false;
      if (notice) notice.hidden = true;
    } catch {
      if (!invalidEvent) console.warn('VietDub: dữ liệu tiến trình không hợp lệ.');
      invalidEvent = true;
      if (notice) {
        notice.textContent = 'Máy chủ gửi cập nhật không hợp lệ. Tải lại trang nếu trạng thái không đổi.';
        notice.hidden = false;
      }
    }
  });
  source.addEventListener('session-expired', () => {
    source.close();
    location.assign('/login');
  });
  if (notice) {
    source.onopen = () => { notice.hidden = true; };
    source.onerror = () => { notice.textContent = retryMessage; notice.hidden = false; };
  }
  addEventListener('pagehide', () => source.close(), { once: true });
  return source;
}

const queueStates = new Set(['queued', 'running', 'paused']);
const exportKeys = ['output', 'srt', 'vtt', 'ass'];

function jobShape(id, state, name, created, position, files = []) {
  return [id, state, name, Date.parse(created) || String(created || ''), String(position || ''), files];
}

function visibleJobs(jobs, view) {
  if (view === 'dashboard') return jobs.slice(0, 5);
  if (view === 'queue') return jobs.filter((job) => queueStates.has(job.state));
  if (view === 'exports') return jobs.filter((job) => job.files?.output);
  return jobs;
}

const jobs = document.querySelector('[data-feed-jobs]');
if (jobs) {
  let renderedList;
  let renderedShape;
  let requestedShape;
  eventFeed('/api/events', 'jobs', (data) => {
    if (!Array.isArray(data.jobs)) throw new Error('Invalid job list');
    const list = jobs.querySelector('[data-list-view]');
    const view = list.dataset.listView;
    const items = visibleJobs(data.jobs, view);
    const rows = [...list.querySelectorAll('[data-job-row]')];
    if (renderedList !== list) {
      renderedList = list;
      renderedShape = JSON.stringify(rows.map((row) => jobShape(
        row.dataset.jobRow, row.dataset.jobState, row.dataset.jobName, row.dataset.jobCreated,
        row.dataset.jobPosition, [...row.querySelectorAll('[data-job-file]')].map((link) => link.dataset.jobFile),
      )));
      requestedShape = null;
    }
    const shape = JSON.stringify(items.map((job) => jobShape(job.id, job.state, job.name, job.created_at,
      job.queue_position, view === 'exports' ? exportKeys.map((key) => job.files[key]).filter(Boolean) : [],
    )));
    if (shape === renderedShape) {
      if (view === 'queue') {
        for (const [index, row] of rows.entries()) {
          const progress = row.querySelector('progress');
          const next = items[index].progress || 0;
          if (progress.value !== next) progress.value = next;
        }
      }
    } else if (shape !== requestedShape) {
      requestedShape = shape;
      window.htmx?.trigger(document.body, 'jobs-changed');
    }
  }, jobs.querySelector('[data-feed-note]'));
  jobs.addEventListener('htmx:responseError', () => { requestedShape = null; });
  jobs.addEventListener('htmx:sendError', () => { requestedShape = null; });
}
