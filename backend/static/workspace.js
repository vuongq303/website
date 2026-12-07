import { eventFeed } from './common.js';
import { request } from './http.js';
import { initializeTimeline } from './timeline.js';
import { projectStatus } from './project_status.js';

const root = document.querySelector('[data-project-feed]');
const id = root.dataset.projectFeed;
const error = root.querySelector('[data-project-error]');
const updateStatus = projectStatus(root.querySelector('[data-project-status]'));
let timeline;
let workspace;
let signature;
let latestJob;
const timelineMemory = { selected: new Set(), expanded: new Set(), audioResults: new Map() };
let busy = false;
const previousLevels = new Map();
const observedVideos = new WeakSet();

function initializeWorkspace() {
  const next = root.querySelector('[data-workspace]');
  if (next === workspace) return;
  timeline?.destroy();
  workspace = next;
  timeline = initializeTimeline(workspace.querySelector('[data-timeline]'), timelineMemory);
  const video = workspace.querySelector('[data-source-video]');
  const showVideoError = () => { workspace.querySelector('[data-video-error]').hidden = false; };
  if (video && !observedVideos.has(video)) {
    observedVideos.add(video);
    video.addEventListener('error', showVideoError, { once: true });
  }
  if (video?.error) showVideoError();
}

function receive(job) {
  if (latestJob && Date.parse(job.updated_at) < Date.parse(latestJob.updated_at)) return;
  latestJob = job;
  updateStatus(job, busy);
  const next = JSON.stringify([job.state, Object.keys(job.files || {}).sort().join(','), job.metadata?.width || '', job.metadata?.audio_tracks?.length || 0]);
  if (signature === next || timeline?.isDirty()) return;
  signature = next;
  window.htmx?.trigger(document.body, 'workspace-changed');
}

root.addEventListener('timeline:idle', () => {
  if (latestJob) receive(latestJob);
});

document.addEventListener('htmx:afterSwap', initializeWorkspace);

initializeWorkspace();
signature = JSON.stringify([workspace.dataset.state, workspace.dataset.files, Number(workspace.dataset.width) || '', Number(workspace.dataset.tracks)]);
eventFeed(`/api/jobs/${id}/events`, 'job', receive, root.querySelector('[data-project-note]'));

function currentLevels() {
  const values = { dialogue: 0, music: 100, effects: 100, translated: 100 };
  for (const input of workspace.querySelectorAll('[data-level]')) values[input.dataset.level] = Number(input.value);
  return values;
}

async function submitAction(action, { body, button, save = false } = {}) {
  if (busy) return;
  busy = true;
  error.hidden = true;
  if (button) button.disabled = true;
  try {
    if (save) await timeline?.save();
    const job = await request(`/api/jobs/${id}/${action}`, { method: 'POST', body });
    receive(job);
  } catch (failure) {
    error.textContent = failure.message;
    error.hidden = false;
  } finally {
    busy = false;
    if (button) button.disabled = false;
    if (latestJob) updateStatus(latestJob);
  }
}

root.addEventListener('submit', (event) => {
  const form = event.target;
  if (!form.matches('[data-start-form], [data-export-form]')) return;
  event.preventDefault();
  const data = new FormData(form);
  const levels = currentLevels();
  const button = event.submitter;
  if (form.matches('[data-start-form]')) {
    const payload = {
      language: data.get('language') || 'auto',
      device: data.get('device') || 'auto',
      separation: data.get('separation') || 'auto',
      review: data.has('review'),
      diarize: data.has('diarize'),
      levels,
    };
    for (const key of ['audio_stream', 'dialogue_stream', 'music_stream', 'effects_stream']) {
      payload[key] = data.get(key) ? Number(data.get(key)) : null;
    }
    submitAction('start', { body: payload, button });
  } else {
    submitAction('render', { body: {
      format: data.get('format'),
      subtitle_mode: data.get('subtitle_mode'),
      keep_original: data.has('keep_original'),
      levels,
    }, button, save: true });
  }
});

function renderLevel(input) {
  const key = input.dataset.level;
  const level = Number(input.value);
  workspace.querySelector(`[data-level-output="${key}"]`).textContent = `${level}%`;
  input.style.setProperty('--slider-value', `${level / 1.5}%`);
  const mute = workspace.querySelector(`[data-mute="${key}"]`);
  mute.setAttribute('aria-pressed', String(level === 0));
  mute.setAttribute('aria-label', `${level ? 'Tắt' : 'Bật'} tiếng ${mute.dataset.trackName} khi xuất`);
}

root.addEventListener('input', (event) => {
  if (event.target.matches('[data-level]')) renderLevel(event.target);
});

root.addEventListener('click', (event) => {
  const button = event.target.closest('button');
  if (!button) return;
  if (button.dataset.jobAction) submitAction(button.dataset.jobAction, { button });
  if (button.dataset.mute) {
    const input = workspace.querySelector(`[data-level="${button.dataset.mute}"]`);
    const level = Number(input.value);
    if (level) previousLevels.set(button.dataset.mute, level);
    input.value = level ? 0 : previousLevels.get(button.dataset.mute) ?? 100;
    renderLevel(input);
  }
  if (button.dataset.listen) {
    const player = workspace.querySelector('.mixer-audio');
    const stop = button.getAttribute('aria-pressed') === 'true';
    for (const item of workspace.querySelectorAll('[data-listen]')) item.setAttribute('aria-pressed', 'false');
    if (stop) {
      player.pause();
      player.hidden = true;
    } else {
      player.src = button.dataset.listen;
      player.setAttribute('aria-label', button.dataset.listenName);
      player.hidden = false;
      button.setAttribute('aria-pressed', 'true');
      player.play().catch(() => {});
    }
  }
});
