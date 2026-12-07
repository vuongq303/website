import { formatLocalTime } from './common.js';

function durationLabel(seconds) {
  if (!Number.isFinite(seconds)) return '—';
  const total = Math.floor(Math.max(seconds, 0));
  const clock = [Math.floor(total / 3600), Math.floor(total / 60) % 60, total % 60];
  return clock.slice(clock[0] > 0 ? 0 : 1).map((value) => String(value).padStart(2, '0')).join(':');
}

export function projectStatus(panel) {
  const stages = JSON.parse(panel.querySelector('[data-stage-labels]').content.textContent);
  const states = JSON.parse(panel.querySelector('[data-state-labels]').content.textContent);
  const badge = panel.querySelector('[data-status-state]');
  const progress = panel.querySelector('progress');
  const actions = panel.querySelector('[data-status-actions]');
  const buttons = [...actions.querySelectorAll('[data-job-action]')];
  const logs = panel.querySelector('[data-status-logs]');
  const list = logs.querySelector('ul');
  const fields = new Map([...panel.querySelectorAll('[data-status-stage], [data-status-percent], [data-status-processed], [data-status-duration], [data-status-elapsed], [data-status-eta], [data-status-position], [data-status-pending], [data-status-message], [data-status-error]')]
    .map((node) => [node.getAttributeNames().find((name) => name.startsWith('data-status-')).slice(12), node]));
  let logSignature = JSON.stringify([...list.children].map((item) => ({
    time: item.querySelector('time')?.dateTime, message: item.querySelector('span').textContent,
  })));

  function show(field, text, visible = Boolean(text)) {
    const node = fields.get(field);
    node.hidden = !visible;
    if (node.textContent !== text) node.textContent = text;
  }

  function showLogs(entries) {
    if (!Array.isArray(entries)) return;
    logs.hidden = entries.length === 0;
    const signature = JSON.stringify(entries);
    if (signature === logSignature) return;
    logSignature = signature;
    const fragment = document.createDocumentFragment();
    for (const entry of entries) {
      const item = document.createElement('li');
      const date = document.createElement('time');
      date.dateTime = entry.time || '';
      date.textContent = formatLocalTime(entry.time);
      const message = document.createElement('span');
      message.textContent = entry.message || '';
      item.append(date, message);
      fragment.append(item);
    }
    list.replaceChildren(fragment);
  }

  return function update(job, submitting = false) {
    if (!Object.hasOwn(states, job.state)) throw new Error('Unknown project state');
    panel.hidden = job.state === 'draft';
    badge.className = `state-pill state-${job.state}`;
    if (badge.lastChild.textContent !== states[job.state]) badge.lastChild.textContent = states[job.state];
    const value = job.progress || 0;
    if (progress.value !== value) progress.value = value;
    show('stage', stages[job.stage] || job.stage || 'Đang chờ cập nhật');
    show('percent', `${value}%`);
    show('processed', `Đã xử lý ${durationLabel(job.processed_seconds)}`);
    show('duration', `Tổng thời lượng ${durationLabel(job.metadata?.duration)}`, Boolean(job.metadata?.duration));
    show('elapsed', `Đã chạy ${durationLabel(job.elapsed_seconds)}`, Number.isFinite(job.elapsed_seconds));
    show('eta', `Còn khoảng ${durationLabel(job.eta_seconds)}`, Number.isFinite(job.eta_seconds));
    show('position', `Vị trí hàng đợi ${job.queue_position || ''}`, Boolean(job.queue_position));
    show('pending', job.pending_action ? `Đang chờ điểm ngắt an toàn để ${job.pending_action === 'pause' ? 'tạm dừng' : 'hủy'}.` : '');
    show('message', job.message || '');
    show('error', job.error || '');
    for (const button of buttons) {
      button.hidden = !button.dataset.jobStates.split(' ').includes(job.state);
      button.disabled = submitting || Boolean(job.pending_action);
    }
    actions.hidden = buttons.every((button) => button.hidden);
    showLogs(job.logs);
  };
}
