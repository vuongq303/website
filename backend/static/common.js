const date = new Intl.DateTimeFormat('vi-VN', { dateStyle: 'short', timeStyle: 'short' });

function localizeTimes(root) {
  for (const time of root.querySelectorAll('[data-local-time]')) {
    const raw = time.getAttribute('datetime');
    const stamp = /^\d{10}(?:\.\d+)?$/.test(raw) ? Number(raw) * 1000 : Date.parse(raw);
    if (Number.isFinite(stamp)) time.textContent = date.format(stamp);
  }
}

localizeTimes(document);
document.addEventListener('htmx:afterSwap', () => localizeTimes(document));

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
  source.addEventListener(name, (event) => {
    try { onEvent(JSON.parse(event.data)); }
    catch (error) { console.error(error); }
  });
  source.addEventListener('session-expired', () => {
    source.close();
    location.assign('/login');
  });
  if (notice) {
    source.onopen = () => { notice.hidden = true; };
    source.onerror = () => { notice.hidden = false; };
  }
  addEventListener('pagehide', () => source.close(), { once: true });
  return source;
}

const jobs = document.querySelector('[data-feed-jobs]');
if (jobs) {
  eventFeed('/api/events', 'jobs', () => {
    window.htmx?.trigger(document.body, 'jobs-changed');
  }, jobs.querySelector('[data-feed-note]'));
}
