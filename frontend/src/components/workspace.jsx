'use client';

import { useEffect, useRef, useState } from 'react';
import { useRouter } from 'next/navigation';
import {
  Activity, Captions, Check, ChevronDown, CircleAlert, CloudUpload, Download, FileVideo,
  Film, Languages, LoaderCircle, Pause, Play, Plus, RefreshCw, Settings2, SlidersHorizontal,
  Sparkles, Timer, X,
} from 'lucide-react';
import { api, downloadUrl, upload } from '../api.js';
import { Mixer } from '../mixer.jsx';
import { Timeline } from '../timeline.jsx';
import { useEventFeed } from './feed.js';
import { CardHeading, dateLabel, StatePill, timeLabel } from './shared.jsx';

const SUPPORTED = /\.(mp4|mkv|avi|mov|webm)$/i;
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

function UploadCard({ onFile, onPause, onResume, uploading, resumable, uploadProgress, busy }) {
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
      {uploading ? <>
        <progress className="upload-progress" aria-label="Tiến độ tải lên" value={uploadProgress} max={100} />
        <button className="button quiet" type="button" onClick={onPause}><Pause size={16} /> Tạm dừng tải lên</button>
      </> : <>
        <p>{resumable ? 'Phần đã tải được giữ trên máy chủ.' : 'hoặc chọn một tệp trên máy tính'}</p>
        {resumable && <button className="button secondary" type="button" onClick={onResume} disabled={busy}><Play size={16} /> Tiếp tục tải lên</button>}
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
    <div className="progress-head"><strong>{STAGES[job.stage] || job.message || 'Đang chờ cập nhật'}</strong><span>{actualProgress.toLocaleString('vi-VN', { maximumFractionDigits: 1 })}%</span></div>
    <progress value={actualProgress} max={100} aria-label="Tiến trình xử lý" />
    <div className="progress-meta"><span><Timer size={15} /> Đã xử lý {timeLabel(job.processed_seconds)}</span>{job.metadata?.duration > 0 && <span>Tổng thời lượng {timeLabel(job.metadata.duration)}</span>}</div>
    <div className="progress-meta progress-timing">
      {Number.isFinite(job.elapsed_seconds) && <span>Đã chạy {timeLabel(job.elapsed_seconds)}</span>}
      {Number.isFinite(job.eta_seconds) && <span>Còn khoảng {timeLabel(job.eta_seconds)}</span>}
      {Number.isFinite(job.queue_position) && <span>Vị trí hàng đợi {job.queue_position}</span>}
    </div>
    {job.pending_action && <p className="job-notice">Đang chờ hoàn tất bước hiện tại để {job.pending_action === 'pause' ? 'tạm dừng' : 'hủy'}.</p>}
    {job.message && <p className="job-notice">{job.message}</p>}
    {job.error && <p role="alert" className="error-line"><CircleAlert size={17} /> {job.error}</p>}
    {actions.length > 0 && <div className="action-row">{actions.map(([label, Icon, value]) => <button className={`button ${value === 'cancel' ? 'quiet' : 'secondary'}`} key={value} type="button" onClick={() => action(value)} disabled={busy || Boolean(job.pending_action)}><Icon size={16} />{label}</button>)}</div>}
    {logs.length > 0 && <details className="logs"><summary>Nhật ký xử lý</summary><ul>{logs.map((log, index) => <li key={`${log.time}-${index}`}><time>{dateLabel(log.time)}</time><span>{log.message}</span></li>)}</ul></details>}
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

export default function Workspace({ userId, initialJob, health, voices }) {
  const router = useRouter();
  const [selected, setSelected] = useState(initialJob?.id || null);
  const [job, setJob] = useState(initialJob);
  const [options, setOptions] = useState({ ...DEFAULT_OPTIONS, ...initialJob?.options });
  const [exportOptions, setExportOptions] = useState({
    format: initialJob?.options?.format || DEFAULT_EXPORT.format,
    subtitle_mode: initialJob?.options?.subtitle_mode || DEFAULT_EXPORT.subtitle_mode,
    keep_original: initialJob?.options?.keep_original ?? DEFAULT_EXPORT.keep_original,
  });
  const [levels, setLevels] = useState({ ...LEVELS, ...initialJob?.options?.levels });
  const [uploading, setUploading] = useState(false);
  const [resumable, setResumable] = useState(false);
  const [uploadProgress, setUploadProgress] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [connection, setConnection] = useState('connecting');
  const video = useRef(null);
  const timeline = useRef(null);
  const currentUpload = useRef(null);
  const fileRef = useRef(null);
  useEventFeed(selected ? `/api/jobs/${selected}/events` : null, 'job', setJob, setConnection);
  useEffect(() => () => currentUpload.current?.abort(), []);

  function newProject() {
    setJob(null);
    setSelected(null);
    setOptions(DEFAULT_OPTIONS);
    setLevels(LEVELS);
    setExportOptions(DEFAULT_EXPORT);
    setError('');
    router.replace('/');
  }

  async function onFile(file) {
    setError('');
    if (!SUPPORTED.test(file.name)) {
      setError('Hãy chọn video MP4, MKV, AVI, MOV hoặc WEBM.');
      return;
    }
    if (file.size === 0) {
      setError('Tệp video không có dữ liệu.');
      return;
    }
    const controller = new AbortController();
    currentUpload.current = controller;
    fileRef.current = file;
    setUploadProgress(0);
    setUploading(true);
    setResumable(false);
    try {
      const next = await upload(file, userId, {
        onBytes: (offset) => setUploadProgress(Math.floor(offset / file.size * 100)),
        signal: controller.signal,
      });
      setJob(next);
      setSelected(next.id);
      router.replace(`/?job=${next.id}`);
    } catch (failure) {
      setResumable(true);
      if (failure.name !== 'AbortError') setError(failure.message);
    } finally {
      currentUpload.current = null;
      setUploading(false);
    }
  }

  async function act(action, body, flushTimeline = false) {
    if (!job || busy) return;
    setBusy(true);
    setError('');
    try {
      if (flushTimeline && timeline.current) await timeline.current();
      const next = await api.action(job.id, action, body);
      setJob(next);
    } catch (failure) {
      setError(failure.message);
    } finally {
      setBusy(false);
    }
  }

  function seek(seconds) {
    if (video.current) video.current.currentTime = seconds;
    video.current?.scrollIntoView({ block: 'center', behavior: 'smooth' });
  }

  function start() {
    const { language, audio_stream, device, separation, review, diarize, dialogue_stream, music_stream, effects_stream } = options;
    act('start', { language, audio_stream, device, separation, review, diarize, dialogue_stream, music_stream, effects_stream, ...exportOptions, levels });
  }

  const editable = job && ['review', 'completed'].includes(job.state);
  const showMixer = job && (job.state === 'draft' || ['dialogue', 'music', 'effects', 'translated'].some((key) => job.files?.[key]));
  return <>
    {error && <div className="app-error" role="alert"><CircleAlert size={19} /><span>{error}</span><button className="icon-button" type="button" aria-label="Đóng thông báo" onClick={() => setError('')}><X size={16} /></button></div>}
    <div className="workspace-grid">
      {job ? <SourceCard key={job.id} job={job} video={video} selectNew={newProject} /> : <UploadCard
        onFile={onFile} uploading={uploading} resumable={resumable} uploadProgress={uploadProgress} busy={busy || uploading}
        onPause={() => currentUpload.current?.abort()} onResume={() => fileRef.current && onFile(fileRef.current)}
      />}
      <SettingsCard options={options} setOptions={setOptions} job={job} health={health} onStart={start} busy={busy || uploading} />
    </div>
    {job && connection === 'reconnecting' && <p className="feed-note" role="status">Đang kết nối lại với tiến trình trên máy chủ.</p>}
    {job && <JobProgress job={job} action={act} busy={busy} />}
    {showMixer && <Mixer key={job.id} files={job.files || {}} levels={levels} setLevels={setLevels} />}
    {editable && <Timeline key={job.id} job={job} voices={voices} seek={seek} busy={busy} saveRef={timeline} />}
    {editable && <ExportCard job={job} value={exportOptions} setValue={setExportOptions} onExport={() => act('render', { ...exportOptions, levels }, true)} busy={busy} />}
  </>;
}
