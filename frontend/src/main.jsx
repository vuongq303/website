import React, { useCallback, useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import {
  Activity, AudioLines, Captions, Check, ChevronDown, ChevronRight, CircleAlert,
  Clapperboard, CloudUpload, Cpu, Download, FileVideo, Film, FolderOpen, Gauge, HardDrive,
  History, Languages, ListMusic, LoaderCircle, Monitor, Pause, Play, Plus, RefreshCw,
  Settings2, ShieldCheck, SlidersHorizontal, Sparkles, Timer, Volume2, VolumeX, Waves, X,
} from 'lucide-react';
import { api, downloadUrl, upload } from './api.js';
import { Mixer } from './mixer.jsx';
import { Timeline } from './timeline.jsx';
import './style.css';

const SUPPORTED = /\.(mp4|mkv|avi|mov|webm)$/i;
const STATES = {
  draft: 'Bản nháp', queued: 'Đang chờ', running: 'Đang xử lý', paused: 'Đã tạm dừng',
  review: 'Chờ duyệt', completed: 'Hoàn tất', cancelled: 'Đã hủy', failed: 'Có lỗi',
};
const STAGES = {
  queued: 'Đang chờ đến lượt', probe: 'Phân tích video', extract: 'Tách đường âm thanh', separate: 'Tách âm thanh',
  transcribe: 'Nhận diện lời thoại', diarize: 'Phân biệt người nói', translate: 'Dịch lời thoại',
  review: 'Duyệt bản dịch', synthesize: 'Tạo giọng nói', synchronize: 'Đồng bộ lời thoại',
  mix: 'Trộn âm thanh', export: 'Xuất video', completed: 'Xuất video hoàn tất',
};
const LANGUAGES = [
  ['auto', 'Tự động nhận diện'], ['en', 'Tiếng Anh'], ['zh', 'Tiếng Trung'],
  ['ja', 'Tiếng Nhật'], ['ko', 'Tiếng Hàn'], ['fr', 'Tiếng Pháp'], ['de', 'Tiếng Đức'],
  ['es', 'Tiếng Tây Ban Nha'], ['ru', 'Tiếng Nga'], ['th', 'Tiếng Thái'],
  ['id', 'Tiếng Indonesia'], ['vi', 'Tiếng Việt'],
];
const LEVELS = { dialogue: 0, music: 100, effects: 100, translated: 100 };
const DEFAULT_OPTIONS = { language: 'auto', audio_stream: null, device: 'auto', separation: 'auto', review: true, diarize: false };
const DEFAULT_EXPORT = { format: 'mp4', subtitle_mode: 'sidecar', keep_original: false };
const DECORATIVE_BARS = [3, 4, 7, 15, 10, 6, 16, 28, 18, 11, 22, 36, 46, 26, 17, 31, 53, 67, 47, 25, 41, 60, 76, 58, 27, 38, 66, 52, 31, 14, 26, 38, 22, 10, 16, 23, 13, 8, 5, 3];
const dateFormat = new Intl.DateTimeFormat('vi-VN', { dateStyle: 'short', timeStyle: 'short' });

function timeLabel(seconds) {
  if (!Number.isFinite(seconds)) return '—';
  const total = Math.floor(seconds);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor(total / 60) % 60;
  const remainder = total % 60;
  return [hours > 0 ? hours : null, String(minutes).padStart(2, '0'), String(remainder).padStart(2, '0')].filter((part) => part !== null).join(':');
}

function dateLabel(value) {
  if (!value) return '—';
  const date = new Date(typeof value === 'number' && value < 1e12 ? value * 1000 : value);
  return Number.isNaN(date.valueOf()) ? '—' : dateFormat.format(date);
}

function stateLabel(job) {
  return STATES[job.state] || job.state;
}

function StatePill({ job }) {
  return <span className={`state-pill state-${job.state}`}><i />{stateLabel(job)}</span>;
}

function CardHeading({ icon: Icon, title, children }) {
  return <div className="card-heading"><div className="heading-icon"><Icon size={19} /></div><h2>{title}</h2>{children}</div>;
}

function SelectField({ id, label, value, onChange, children, disabled, icon: Icon }) {
  return <label className="field" htmlFor={id}>
    <span>{label}</span>
    <div className={`select-wrap${Icon ? ' select-icon' : ''}`}>
      {Icon && <Icon size={16} />}
      <select id={id} value={value} onChange={onChange} disabled={disabled}>{children}</select>
      <ChevronDown size={15} className="select-chevron" />
    </div>
  </label>;
}

function Checkbox({ children, checked, onChange, disabled }) {
  return <label className="checkbox-row"><input type="checkbox" checked={checked} onChange={onChange} disabled={disabled} /><span>{children}</span></label>;
}

function Sidebar({ page, navigate, health }) {
  const items = [
    { id: 'workspace', label: 'Không gian làm việc', icon: Clapperboard },
    { id: 'history', label: 'Lịch sử xử lý', icon: History },
    { id: 'system', label: 'Hệ thống', icon: Settings2 },
  ];
  return <aside className="sidebar">
    <button className="brand" onClick={() => navigate('workspace')} aria-label="VietDub, trang chủ">
      <span className="brand-icon"><AudioLines size={24} strokeWidth={2.3} /></span>
      <span><strong>VietDub<span className="brand-period">.</span></strong><small>AI Video Translator</small></span>
    </button>
    <nav aria-label="Điều hướng chính" className="navigation">
      {items.map(({ id, label, icon: Icon }) => (
        <button key={id} className={page === id ? 'nav-button active' : 'nav-button'} onClick={() => navigate(id)} aria-current={page === id ? 'page' : undefined}>
          <Icon size={19} strokeWidth={1.8} /><span>{label}</span>
        </button>
      ))}
    </nav>
    <div className="sidebar-bottom">
      <div className="sidebar-status">
        <span className="sidebar-status-icon"><Monitor size={17} /></span>
        <span><strong>Môi trường cục bộ</strong><small><i className={health?.status === 'ok' ? 'live-dot' : 'muted-dot'} />{health?.status === 'ok' ? 'Đã kết nối' : health ? 'Cần kiểm tra' : 'Chưa kết nối'}</small></span>
      </div>
    </div>
  </aside>;
}

function Hero() {
  return <section className="hero">
    <div className="hero-copy">
      <div className="hero-tag"><Sparkles size={13} /> AI VIDEO TRANSLATOR</div>
      <h1>Dịch &amp; lồng tiếng video</h1>
      <p>Chuyển lời thoại trong video sang tiếng Việt bằng AI chạy trên máy của bạn.</p>
    </div>
    <div className="hero-wave" aria-hidden="true">{DECORATIVE_BARS.map((height, index) => <i key={index} style={{ '--height': `${height}px`, '--strength': 0.13 + height / 110 }} />)}</div>
  </section>;
}

function UploadCard({ onFile, uploading, uploadProgress, busy }) {
  const input = useRef(null);
  const [dragged, setDragged] = useState(false);
  return <section className="card upload-card">
    <CardHeading icon={FileVideo} title="Video nguồn" />
    <input ref={input} className="visually-hidden" type="file" accept=".mp4,.mkv,.avi,.mov,.webm" aria-label="Tải video lên" tabIndex="-1" onChange={(event) => {
      if (event.target.files[0]) onFile(event.target.files[0]);
      event.target.value = '';
    }} />
    <div
      className={`dropzone${dragged ? ' dragged' : ''}`}
      onDragOver={(event) => { event.preventDefault(); if (!busy) setDragged(true); }}
      onDragLeave={(event) => { if (!event.currentTarget.contains(event.relatedTarget)) setDragged(false); }}
      onDrop={(event) => { event.preventDefault(); setDragged(false); if (!busy && event.dataTransfer.files[0]) onFile(event.dataTransfer.files[0]); }}
    >
      <span className="upload-icon">{uploading ? <LoaderCircle className="spin" size={30} /> : <CloudUpload size={32} strokeWidth={1.65} />}</span>
      <h3>{uploading ? (uploadProgress === 100 ? 'Đang phân tích video' : 'Đang tải video lên') : 'Kéo thả video vào đây'}</h3>
      {uploading ? <progress className="upload-progress" aria-label="Tiến độ tải lên" value={uploadProgress} max={100} /> : <>
        <p>hoặc chọn một tệp trên máy tính</p>
        <button className="button primary" type="button" onClick={() => input.current?.click()} disabled={busy}><Plus size={17} /> Chọn video</button>
      </>}
      <div className="file-types" aria-label="Định dạng hỗ trợ">{['MP4', 'MKV', 'AVI', 'MOV', 'WEBM'].map((format) => <span key={format}>{format}</span>)}</div>
    </div>
  </section>;
}

function SourceCard({ job, video, selectNew }) {
  const [previewError, setPreviewError] = useState(false);
  const metadata = job.metadata || {};
  return <section className="card source-card">
    <CardHeading icon={FileVideo} title="Video nguồn">
      <button className="button quiet compact" type="button" onClick={selectNew}><Plus size={16} /> Video mới</button>
    </CardHeading>
    <div className="video-frame">
      {job.files?.source
        ? <video key={job.id} ref={video} src={job.files.source} controls preload="metadata" aria-label="Video nguồn" onError={() => setPreviewError(true)} />
        : <div className="missing-video"><Film size={35} /><p>Không có video để xem trước.</p></div>}
    </div>
    {previewError && <p className="job-notice">Trình duyệt không hỗ trợ xem tệp này. Hãy tải tệp để mở trên máy.</p>}
    <div className="source-meta">
      <span className="source-file-icon"><Film size={19} /></span>
      <div><strong title={job.name}>{job.name}</strong><p>{timeLabel(metadata.duration)}{metadata.width && metadata.height ? ` · ${metadata.width} × ${metadata.height}` : ''}{metadata.fps ? ` · ${Number(metadata.fps).toLocaleString('vi-VN', { maximumFractionDigits: 2 })} FPS` : ''}</p></div>
      {job.files?.source && <a className="icon-button" href={downloadUrl(job.files.source)} aria-label="Tải video nguồn" title="Tải video nguồn"><Download size={17} /></a>}
    </div>
  </section>;
}

function SettingsCard({ options, setOptions, job, health, onStart, busy }) {
  const [advanced, setAdvanced] = useState(false);
  const draft = job?.state === 'draft';
  const config = job && !draft ? { ...DEFAULT_OPTIONS, ...job.options } : options;
  const tracks = job?.metadata?.audio_tracks || [];
  const patch = (key, value) => setOptions((current) => ({ ...current, [key]: value }));
  const controlsDisabled = Boolean(job && !draft) || busy;
  const description = (track) => [
    `#${track.index}`, track.title || track.role || track.language || 'Âm thanh',
    track.channels ? `${track.channels} kênh` : null, track.codec?.toUpperCase(),
  ].filter(Boolean).join(' · ');
  function trackField(key, label) {
    return <SelectField id={key} label={label} value={config[key] ?? ''} disabled={controlsDisabled || !tracks.length} onChange={(event) => patch(key, event.target.value === '' ? null : Number(event.target.value))}>
      <option value="">Tự động</option>
      {tracks.map((track) => <option key={track.index} value={track.index}>{description(track)}</option>)}
    </SelectField>;
  }
  return <section className="card settings-card">
    <CardHeading icon={SlidersHorizontal} title="Cấu hình xử lý" />
    <div className="settings-content">
      <SelectField id="source-language" label="Ngôn ngữ gốc" icon={Languages} value={config.language} disabled={controlsDisabled} onChange={(event) => patch('language', event.target.value)}>
        {LANGUAGES.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </SelectField>
      <div className="field"><span>Ngôn ngữ đích</span><div className="read-only"><span className="vn-flag" aria-hidden="true">★</span> Tiếng Việt <Check size={16} /></div></div>
      {trackField('audio_stream', 'Đường âm thanh nguồn')}
      <Checkbox disabled={controlsDisabled} checked={Boolean(config.review)} onChange={(event) => patch('review', event.target.checked)}>Dừng để duyệt bản dịch</Checkbox>
      <button className="advanced-toggle" type="button" aria-expanded={advanced} onClick={() => setAdvanced((value) => !value)}><Settings2 size={15} /> Tùy chọn nâng cao <ChevronDown size={15} className={advanced ? 'turned' : ''} /></button>
      {advanced && <div className="advanced-fields">
        <SelectField id="device" label="Thiết bị xử lý" value={config.device} disabled={controlsDisabled} onChange={(event) => patch('device', event.target.value)}>
          <option value="auto">Tự động</option><option value="cpu">CPU</option><option value="cuda" disabled={!health?.gpu?.available}>GPU NVIDIA (CUDA)</option>
        </SelectField>
        <SelectField id="separation" label="Tách lời thoại, nhạc và hiệu ứng" value={config.separation} disabled={controlsDisabled} onChange={(event) => patch('separation', event.target.value)}>
          <option value="auto">Tự động</option><option value="tracks">Dùng các đường âm thanh đã chọn</option><option value="bandit" disabled={!health?.separation}>Mô hình BandIt</option><option value="none">Chỉ dùng đường âm thanh thoại</option>
        </SelectField>
        {trackField('dialogue_stream', 'Lời thoại gốc')}
        {trackField('music_stream', 'Nhạc nền')}
        {trackField('effects_stream', 'Hiệu ứng và môi trường')}
        <Checkbox disabled={controlsDisabled || !health?.diarization} checked={Boolean(config.diarize)} onChange={(event) => patch('diarize', event.target.checked)}>Tự động phân biệt người nói</Checkbox>
        {!health?.diarization && <small className="field-note">Cần cài mô hình phân biệt người nói để bật tùy chọn này.</small>}
      </div>}
    </div>
    {(!job || draft) && <button className="button primary start-button" type="button" onClick={onStart} disabled={!draft || busy}><Sparkles size={17} /> Bắt đầu xử lý</button>}
  </section>;
}

function JobProgress({ job, action, busy }) {
  if (job.state === 'draft') return null;
  const actions = {
    queued: [['Hủy', X, 'cancel']],
    running: [['Tạm dừng', Pause, 'pause'], ['Hủy', X, 'cancel']],
    paused: [['Tiếp tục', Play, 'resume'], ['Hủy', X, 'cancel']],
    failed: [['Thử lại', RefreshCw, 'retry']],
    cancelled: [['Thử lại', RefreshCw, 'retry']],
  }[job.state] || [];
  const actualProgress = Number.isFinite(job.progress) ? Math.min(100, Math.max(0, job.progress)) : 0;
  const logs = job.logs || [];
  return <section className="card progress-card">
    <CardHeading icon={Activity} title="Tiến trình xử lý"><StatePill job={job} /></CardHeading>
    <div className="progress-head"><strong>{STAGES[job.stage] || job.stage || stateLabel(job)}</strong><span>{actualProgress.toLocaleString('vi-VN', { maximumFractionDigits: 1 })}%</span></div>
    <progress value={actualProgress} max={100} aria-label="Tiến trình xử lý" />
    <div className="progress-meta"><span><Timer size={15} /> Đã xử lý {timeLabel(job.processed_seconds)}</span>{job.metadata?.duration > 0 && <span>Tổng thời lượng {timeLabel(job.metadata.duration)}</span>}</div>
    {job.pending_action && <p className="job-notice">Đang chờ hoàn tất bước hiện tại để {job.pending_action === 'pause' ? 'tạm dừng' : 'hủy'}.</p>}
    {job.message && <p className="job-notice">{job.message}</p>}
    {job.error && <p role="alert" className="error-line"><CircleAlert size={17} /> {job.error}</p>}
    {actions.length > 0 && <div className="action-row">{actions.map(([label, Icon, value]) => <button className={`button ${value === 'cancel' ? 'quiet' : 'secondary'}`} key={value} type="button" onClick={() => action(value)} disabled={busy || Boolean(job.pending_action)}><Icon size={16} />{label}</button>)}</div>}
    {logs.length > 0 && <details className="logs"><summary>Nhật ký xử lý</summary><ul>{logs.map((log, index) => <li key={`${log.time}-${index}`}><time>{dateLabel(log.time)}</time><span>{log.message}</span></li>)}</ul></details>}
  </section>;
}

function JobsTable({ jobs, open, history, showHistory, loading }) {
  return <section className="card jobs-card">
    <CardHeading icon={ListMusic} title={history ? 'Tất cả tác vụ' : 'Tác vụ gần đây'}>
      {!history && jobs.length > 0 && <button className="button quiet compact" type="button" onClick={showHistory}>Xem tất cả <ChevronRight size={16} /></button>}
    </CardHeading>
    {jobs.length === 0 ? <div className="empty-jobs">
      <span className="empty-icon">{loading ? <LoaderCircle className="spin" size={22} /> : <FolderOpen size={24} strokeWidth={1.65} />}</span>
      <div><strong>{loading ? 'Đang tải tác vụ' : 'Chưa có tác vụ nào'}</strong><p>{loading ? 'Đang đọc hàng đợi trên máy.' : 'Video bạn tải lên sẽ xuất hiện tại đây.'}</p></div>
    </div> : <ul className="jobs-list">
      {(history ? jobs : jobs.slice(0, 5)).map((job) => <li key={job.id}>
        <button type="button" onClick={() => open(job.id)}>
          <span className="recent-icon"><Film size={18} /></span><span className="recent-name"><strong title={job.name}>{job.name}</strong><small>{dateLabel(job.created_at)}</small></span><StatePill job={job} /><ChevronRight size={17} />
        </button>
      </li>)}
    </ul>}
  </section>;
}

function ExportCard({ job, value, setValue, onExport, busy }) {
  const files = job.files || {};
  const options = [['srt', 'SRT'], ['vtt', 'VTT'], ['ass', 'ASS']];
  const patch = (key, next) => setValue((current) => ({ ...current, [key]: next }));
  return <section className="card export-card">
    <CardHeading icon={Download} title="Xuất video" />
    <div className="export-fields">
      <SelectField id="format" label="Định dạng video" value={value.format} onChange={(event) => patch('format', event.target.value)}><option value="mp4">MP4</option><option value="mkv">MKV</option></SelectField>
      <SelectField id="subtitles" label="Phụ đề" icon={Captions} value={value.subtitle_mode} onChange={(event) => patch('subtitle_mode', event.target.value)}>
        <option value="sidecar">Tệp phụ đề rời</option><option value="soft">Đính kèm, bật tắt được</option><option value="burn">Gắn vào hình ảnh</option><option value="none">Không dùng phụ đề</option>
      </SelectField>
      <Checkbox checked={value.keep_original} onChange={(event) => patch('keep_original', event.target.checked)}>Giữ thêm đường âm thanh gốc</Checkbox>
    </div>
    <div className="action-row">
      <button className="button primary" type="button" onClick={onExport} disabled={busy}><Sparkles size={17} /> {job.state === 'review' ? 'Lồng tiếng và xuất video' : 'Xuất lại video'}</button>
      {files.output && <a className="button secondary" href={downloadUrl(files.output)}><Download size={17} /> Tải video</a>}
      {options.filter(([key]) => files[key]).map(([key, label]) => <a className="button quiet" key={key} href={downloadUrl(files[key])}><Download size={16} /> {label}</a>)}
    </div>
  </section>;
}

function SystemPage({ health, reload, loading }) {
  const disk = health?.disk?.free_bytes;
  const availability = (value) => value ? 'Sẵn sàng' : 'Chưa sẵn sàng';
  const label = (value) => value ? 'ready' : 'unavailable';
  const entries = [
    [Monitor, 'FFmpeg', availability(health?.ffmpeg), label(health?.ffmpeg)],
    [Activity, 'FFprobe', availability(health?.ffprobe), label(health?.ffprobe)],
    [Cpu, 'Thiết bị xử lý', health?.gpu?.available ? (health.gpu.name || 'GPU NVIDIA (CUDA)') : 'CPU', ''],
    [HardDrive, 'Dung lượng trống', Number.isFinite(disk) ? `${(disk / (1024 ** 3)).toLocaleString('vi-VN', { maximumFractionDigits: 1 })} GiB` : 'Chưa xác định', ''],
    [Languages, 'Ollama Qwen', health?.ollama?.installed ? health.ollama.model : 'Chưa tải mô hình', label(health?.ollama?.installed)],
    [Waves, 'Tách âm thanh bằng AI', availability(health?.separation), label(health?.separation)],
    [Volume2, 'Phân biệt người nói', availability(health?.diarization), label(health?.diarization)],
  ];
  return <section className="card system-card">
    <CardHeading icon={Monitor} title="Môi trường xử lý"><button type="button" className="button quiet compact" disabled={loading} onClick={reload}><RefreshCw size={16} className={loading ? 'spin' : ''} /> Kiểm tra lại</button></CardHeading>
    <ul className="system-list">{entries.map(([Icon, name, value, className]) => <li key={name}><Icon size={19} /><strong>{name}</strong><span className={className}>{value}</span></li>)}</ul>
  </section>;
}

function App() {
  const [page, setPage] = useState('workspace');
  const [jobs, setJobs] = useState([]);
  const [selected, setSelected] = useState(null);
  const [health, setHealth] = useState(null);
  const [voices, setVoices] = useState([]);
  const [options, setOptions] = useState(DEFAULT_OPTIONS);
  const [exportOptions, setExportOptions] = useState(DEFAULT_EXPORT);
  const [levels, setLevels] = useState(LEVELS);
  const [uploading, setUploading] = useState(false);
  const [uploadProgress, setUploadProgress] = useState(0);
  const [loadingJobs, setLoadingJobs] = useState(true);
  const [loadingHealth, setLoadingHealth] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const video = useRef(null);
  const timeline = useRef(null);
  const job = jobs.find((item) => item.id === selected);
  const selectedId = useRef(null);
  selectedId.current = selected;
  const updating = useRef(false);
  const interacting = useRef(false);

  const refresh = useCallback(async (signal) => {
    if (updating.current || interacting.current) return;
    updating.current = true;
    try {
      const id = selectedId.current;
      const [data, detail] = await Promise.all([
        api.jobs(signal), id ? api.job(id, signal).catch(() => null) : null,
      ]);
      if (!interacting.current) setJobs((current) => (data.jobs || []).map((item) => {
        if (item.id === detail?.id) return detail;
        const previous = current.find((entry) => entry.id === item.id);
        return previous?.logs ? { ...item, logs: previous.logs } : item;
      }));
    } catch (failure) {
      if (failure.name !== 'AbortError' && !interacting.current) setError(failure.message);
    } finally {
      updating.current = false;
      if (!signal?.aborted) setLoadingJobs(false);
    }
  }, []);

  const refreshHealth = useCallback(async (signal) => {
    setLoadingHealth(true);
    const checks = await Promise.allSettled([api.health(signal), api.voices(signal)]);
    if (signal?.aborted) return;
    if (checks[0].status === 'fulfilled') setHealth(checks[0].value);
    else setHealth(null);
    if (checks[1].status === 'fulfilled') setVoices(checks[1].value.voices || []);
    setLoadingHealth(false);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    refresh(controller.signal);
    refreshHealth(controller.signal);
    const timer = setInterval(() => refresh(controller.signal), 1800);
    return () => { clearInterval(timer); controller.abort(); };
  }, [refresh, refreshHealth]);

  const mergeJob = (next) => {
    if (next?.id) setJobs((current) => [next, ...current.filter((item) => item.id !== next.id)]);
  };

  function openJob(id) {
    const next = jobs.find((item) => item.id === id);
    setOptions({ ...DEFAULT_OPTIONS, ...(next?.options || {}) });
    const saved = next?.options || {};
    setExportOptions({ format: saved.format ?? DEFAULT_EXPORT.format, subtitle_mode: saved.subtitle_mode ?? DEFAULT_EXPORT.subtitle_mode, keep_original: saved.keep_original ?? DEFAULT_EXPORT.keep_original });
    setLevels({ ...LEVELS, ...saved.levels });
    setSelected(id);
    setPage('workspace');
    setError('');
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }

  function newProject() {
    setSelected(null);
    setOptions(DEFAULT_OPTIONS);
    setLevels(LEVELS);
    setExportOptions(DEFAULT_EXPORT);
    setError('');
    setPage('workspace');
  }

  async function onFile(file) {
    setError('');
    if (!SUPPORTED.test(file.name)) {
      setError('Hãy chọn video MP4, MKV, AVI, MOV hoặc WEBM.');
      return;
    }
    setUploadProgress(0);
    setUploading(true);
    interacting.current = true;
    try {
      const next = await upload(file, setUploadProgress);
      mergeJob(next);
      setSelected(next.id);
    } catch (failure) {
      setError(failure.message);
    } finally {
      setUploading(false);
      interacting.current = false;
    }
  }

  async function act(action, body, flushTimeline = false) {
    if (!job || interacting.current) return;
    interacting.current = true;
    setBusy(true);
    setError('');
    try {
      if (flushTimeline && timeline.current) await timeline.current();
      const next = await api.action(job.id, action, body);
      mergeJob(next);
    } catch (failure) {
      setError(failure.message);
    } finally {
      setBusy(false);
      interacting.current = false;
    }
  }

  function seek(seconds) {
    if (video.current) video.current.currentTime = seconds;
    video.current?.scrollIntoView({ block: 'center', behavior: 'smooth' });
  }

  const editAllowed = job && ['review', 'completed'].includes(job.state);
  const showMixer = job && (job.state === 'draft' || ['dialogue', 'music', 'effects', 'translated'].some((key) => job.files?.[key]));
  return <div className="app-shell">
    <Sidebar page={page} navigate={setPage} health={health} />
    <div className="app-main">
      <header className="topbar">
        <span className="topbar-path"><Clapperboard size={17} /> <span>VietDub</span><ChevronRight size={14} /><strong>{{ workspace: 'Không gian làm việc', history: 'Lịch sử xử lý', system: 'Hệ thống' }[page]}</strong></span>
        <span className="local-chip"><ShieldCheck size={15} /> Xử lý cục bộ</span>
      </header>
      <main className="content">
        {error && <div className="app-error" role="alert"><CircleAlert size={19} /><span>{error}</span><button className="icon-button" type="button" aria-label="Đóng thông báo" onClick={() => setError('')}><X size={16} /></button></div>}
        {page === 'workspace' && <>
          <Hero />
          <div className="workspace-grid">
            {job ? <SourceCard key={job.id} job={job} video={video} selectNew={newProject} /> : <UploadCard onFile={onFile} uploading={uploading} uploadProgress={uploadProgress} busy={busy || uploading} />}
            <SettingsCard options={options} setOptions={setOptions} job={job} health={health} onStart={() => act('start', { ...options, ...exportOptions, levels })} busy={busy || uploading} />
          </div>
          {job && <JobProgress job={job} action={act} busy={busy} />}
          {showMixer && <Mixer key={job.id} files={job.files || {}} levels={levels} setLevels={setLevels} />}
          {editAllowed && <Timeline key={job.id} job={job} voices={voices} seek={seek} busy={busy} saveRef={timeline} />}
          {editAllowed && <ExportCard job={job} value={exportOptions} setValue={setExportOptions} onExport={() => act('render', { ...exportOptions, levels }, true)} busy={busy} />}
          <JobsTable jobs={jobs} open={openJob} showHistory={() => setPage('history')} loading={loadingJobs} />
        </>}
        {page === 'history' && <><div className="page-heading"><div><h1>Lịch sử xử lý</h1><p>Xem trạng thái và mở lại video đã tải lên.</p></div><button type="button" className="button primary" onClick={newProject}><Plus size={17} /> Video mới</button></div><JobsTable jobs={jobs} open={openJob} loading={loadingJobs} history /></>}
        {page === 'system' && <><div className="page-heading"><div><h1>Hệ thống</h1><p>Kiểm tra thiết bị, thư viện và mô hình AI trên máy.</p></div></div><SystemPage health={health} reload={() => refreshHealth()} loading={loadingHealth} /></>}
        <footer className="page-footer"><span>VietDub</span><span><Gauge size={15} /> {health?.gpu?.available ? 'NVIDIA CUDA' : 'CPU'}<i />{health?.ffmpeg ? 'FFmpeg sẵn sàng' : 'FFmpeg chưa sẵn sàng'}</span></footer>
      </main>
    </div>
  </div>;
}

createRoot(document.getElementById('root')).render(<App />);
