import { request } from './http.js';

const statusPath = '/api/models/bandit';
const activeStates = new Set(['checking', 'queued', 'downloading', 'installing', 'verifying']);
const views = {
  missing: ['warning', 'Chưa cài đặt'],
  checking: ['warning', 'Đang kiểm tra'],
  queued: ['warning', 'Đang chờ cài đặt'],
  downloading: ['warning', 'Đang tải'],
  installing: ['warning', 'Đang cài đặt'],
  verifying: ['warning', 'Đang xác minh'],
  ready: ['pass', 'Sẵn sàng'],
  failed: ['failed', 'Cài đặt thất bại'],
};
const phases = {
  source: 'Tải mã nguồn BandIt',
  checkpoint: 'Tải trọng số BandIt',
  dependencies: 'Cài thư viện',
  extract: 'Giải nén',
  verify: 'Xác minh mô hình',
};
const initialized = new WeakSet();
const format = new Intl.NumberFormat('vi-VN', { maximumFractionDigits: 1 });

function displayBytes(bytes) {
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  let index = 0;
  while (bytes >= 1024 && index < units.length - 1) {
    bytes /= 1024;
    index += 1;
  }
  return format.format(bytes) + ' ' + units[index];
}

function displayDuration(value) {
  const seconds = Math.max(0, Math.ceil(value));
  const clock = [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60];
  return clock.slice(clock[0] > 0 ? 0 : 1).map((part) => String(part).padStart(2, '0')).join(':');
}

function installPanel(panel) {
  const install = panel.querySelector('[data-bandit-install]');
  const refresh = panel.querySelector('[data-bandit-refresh]');
  const badge = panel.querySelector('[data-bandit-badge]');
  const badgeLabel = badge.querySelector('span');
  const message = panel.querySelector('[data-bandit-message]');
  const error = panel.querySelector('[data-bandit-error]');
  const meter = panel.querySelector('[data-bandit-meter]');
  const phase = panel.querySelector('[data-bandit-phase]');
  const percent = panel.querySelector('[data-bandit-percent]');
  const progress = panel.querySelector('[data-bandit-progress]');
  const metrics = panel.querySelector('[data-bandit-metrics]');
  const option = panel.closest('[data-workspace]')?.querySelector('[data-bandit-option]');
  let state = panel.dataset.state;
  let busy = false;
  let allowed = !install.disabled;
  let timer;

  function showError(text) {
    error.hidden = !text;
    error.textContent = text || '';
  }

  function refreshControls() {
    refresh.disabled = busy;
    install.hidden = state === 'ready';
    install.disabled = busy || !allowed || activeStates.has(state);
    install.querySelector('span').textContent = state === 'failed' ? 'Thử lại cài đặt' : 'Cài đặt BandIt';
  }

  function showStatus(result) {
    state = result.state;
    allowed = result.can_install !== false;
    panel.dataset.state = state;
    const [style, label] = views[state] || ['unknown', 'Chưa xác định'];
    badge.className = 'check-badge check-' + style;
    if (badgeLabel.textContent !== label) badgeLabel.textContent = label;
    message.textContent = result.message && result.message !== result.error ? result.message : '';
    showError(result.error);
    meter.hidden = !activeStates.has(state);
    phase.textContent = (state === 'downloading' && phases[result.asset]) || phases[result.phase] || label;

    const downloading = state === 'downloading';
    if (downloading && Number.isFinite(result.percent)) {
      progress.value = result.percent;
      percent.textContent = format.format(result.percent) + '%';
    } else {
      progress.removeAttribute('value');
      percent.textContent = '';
    }
    const parts = [];
    if ((state === 'missing' || state === 'failed') && result.bytes_downloaded > 0) {
      parts.push('Đã giữ ' + displayBytes(result.bytes_downloaded));
    } else if (downloading) {
      if (Number.isFinite(result.bytes_downloaded)) {
        parts.push('Đã tải ' + displayBytes(result.bytes_downloaded));
        if (Number.isFinite(result.total_bytes)) parts[0] += ' / ' + displayBytes(result.total_bytes);
        else parts.push('Chưa xác định tổng dung lượng');
      }
      if (Number.isFinite(result.speed_bytes_per_second)) {
        parts.push(displayBytes(result.speed_bytes_per_second) + '/s');
      }
      if (Number.isFinite(result.eta_seconds)) parts.push('Còn khoảng ' + displayDuration(result.eta_seconds));
    }
    metrics.textContent = parts.join(' · ');
    metrics.hidden = !parts.length;
    if (option) option.disabled = state !== 'ready';
  }

  async function update(start = false) {
    if (busy || !panel.isConnected) return;
    clearTimeout(timer);
    busy = true;
    refreshControls();
    let failureStatus;
    let retry = false;
    try {
      let result;
      if (start) {
        try {
          result = await request(statusPath + '/install', { method: 'POST' });
        } catch (failure) {
          if (failure.status !== 409) throw failure;
        }
      }
      showStatus(result || await request(statusPath));
    } catch (failure) {
      showError(failure.message);
      failureStatus = failure.status;
      retry = true;
    } finally {
      busy = false;
      refreshControls();
      if (panel.isConnected && activeStates.has(state) && failureStatus !== 401 && failureStatus !== 403) {
        timer = setTimeout(update, retry ? 4000 : 1400);
      }
    }
  }

  install.addEventListener('click', () => update(true));
  refresh.addEventListener('click', () => update());
  addEventListener('pagehide', () => clearTimeout(timer), { once: true });
  update();
}

function initialize() {
  for (const panel of document.querySelectorAll('[data-bandit][data-authenticated=true]')) {
    if (initialized.has(panel)) continue;
    initialized.add(panel);
    installPanel(panel);
  }
}

initialize();
document.addEventListener('htmx:afterSwap', initialize);
