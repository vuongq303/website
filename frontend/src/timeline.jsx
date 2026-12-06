import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Captions, ChevronLeft, ChevronRight, CircleAlert, LoaderCircle, Play, Plus, Save, Search, Users } from 'lucide-react';
import { api } from './api.js';

const PAGE_LENGTH = 40;
const DEFAULT_SPEED = 1;
const DEFAULT_PITCH = 0;

function displayTime(seconds) {
  if (!Number.isFinite(seconds)) return '—';
  const millis = Math.round(seconds * 1000);
  const hours = String(Math.floor(millis / 3600000)).padStart(2, '0');
  const minutes = String(Math.floor(millis / 60000) % 60).padStart(2, '0');
  const remainder = (millis % 60000 / 1000).toFixed(3).padStart(6, '0');
  return `${hours}:${minutes}:${remainder.replace(/\.000$/, '')}`;
}

function normalize(segment) {
  return {
    ...segment,
    voice: segment.voice || '',
    rate: segment.rate ?? DEFAULT_SPEED,
    pitch: segment.pitch ?? DEFAULT_PITCH,
    speaker: segment.speaker || '',
    gender: segment.gender || '',
  };
}

function normalizeSpeakers(speakers, segments) {
  const known = new Map((speakers || []).map((speaker) => [speaker.id, speaker]));
  for (const segment of segments) {
    if (!segment.speaker || known.has(segment.speaker)) continue;
    known.set(segment.speaker, {
      id: segment.speaker, name: `Nhân vật ${known.size + 1}`,
      voice: segment.voice || null, gender: segment.gender || null,
    });
  }
  return [...known.values()];
}

function VoiceField({ id, voices, value, onChange, disabled }) {
  return <select id={id} value={value} onChange={onChange} disabled={disabled}>
    <option value="">Giọng mặc định</option>
    {value && !voices.some((voice) => voice.id === value) && <option value={value}>{value}</option>}
    {voices.map((voice) => <option key={voice.id} value={voice.id} disabled={voice.available === false}>{[voice.name, voice.region, voice.available === false ? 'Chưa cài' : null].filter(Boolean).join(' · ')}</option>)}
  </select>;
}

export function Timeline({ job, voices, seek, busy, saveRef }) {
  const [segments, setSegments] = useState([]);
  const [speakerProfiles, setSpeakerProfiles] = useState([]);
  const [loaded, setLoaded] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [search, setSearch] = useState('');
  const [warningOnly, setWarningOnly] = useState(false);
  const [page, setPage] = useState(0);
  const [opened, setOpened] = useState(null);
  const [preview, setPreview] = useState(null);
  const [previewing, setPreviewing] = useState(null);
  const previewRequest = useRef(null);

  useEffect(() => {
    const abort = new AbortController();
    api.timeline(job.id, abort.signal).then((result) => {
      const lines = (result.segments || []).map(normalize);
      setSegments(lines);
      setSpeakerProfiles(normalizeSpeakers(result.speakers, lines));
      setLoaded(true);
    }).catch((failure) => {
      if (failure.name !== 'AbortError') setError(failure.message);
    });
    return () => abort.abort();
  }, [job.id]);

  useEffect(() => () => previewRequest.current?.abort(), []);

  const save = useCallback(async () => {
    if (!dirty) return;
    setError('');
    setSaving(true);
    try {
      for (const segment of segments) {
        if (!Number.isFinite(segment.start) || !Number.isFinite(segment.end) || segment.start < 0 || segment.end <= segment.start) {
          throw new Error('Thời điểm kết thúc của mỗi câu phải lớn hơn thời điểm bắt đầu.');
        }
        if (!Number.isFinite(segment.rate) || segment.rate < 0.5 || segment.rate > 2 || !Number.isFinite(segment.pitch) || Math.abs(segment.pitch) > 12) {
          throw new Error('Tốc độ đọc phải từ 0,5 đến 2 và cao độ phải từ −12 đến 12 bán âm.');
        }
        if (job.metadata?.duration && segment.end > job.metadata.duration + 0.001) {
          throw new Error('Mốc thời gian của lời thoại vượt quá thời lượng video.');
        }
      }
      const payload = segments.map((segment) => ({
        ...segment, voice: segment.voice || null, gender: segment.gender || null,
      }));
      const result = await api.updateTimeline(job.id, payload, speakerProfiles);
      if (result.segments) {
        const lines = result.segments.map(normalize);
        setSegments(lines);
        setSpeakerProfiles(normalizeSpeakers(result.speakers, lines));
      }
      setDirty(false);
    } catch (failure) {
      setError(failure.message);
      throw failure;
    } finally {
      setSaving(false);
    }
  }, [dirty, job.id, job.metadata?.duration, segments, speakerProfiles]);

  useEffect(() => {
    saveRef.current = save;
    return () => { saveRef.current = null; };
  }, [save, saveRef]);

  const query = search.trim().toLocaleLowerCase('vi');
  const speakersById = useMemo(() => new Map(speakerProfiles.map((speaker) => [speaker.id, speaker])), [speakerProfiles]);
  const filtered = useMemo(() => segments.filter((segment) => {
    const speaker = speakersById.get(segment.speaker);
    const content = `${segment.text || ''} ${segment.translation || ''} ${speaker?.name || segment.speaker || ''}`.toLocaleLowerCase('vi');
    return (!warningOnly || segment.warning) && (!query || content.includes(query));
  }), [query, segments, speakersById, warningOnly]);
  const pageCount = Math.max(1, Math.ceil(filtered.length / PAGE_LENGTH));
  const displayedPage = Math.min(page, pageCount - 1);
  const displayed = filtered.slice(displayedPage * PAGE_LENGTH, (displayedPage + 1) * PAGE_LENGTH);

  function update(id, patch) {
    setSegments((current) => current.map((segment) => segment.id === id ? { ...segment, ...patch } : segment));
    setDirty(true);
  }

  function updateSpeaker(speaker, patch) {
    setSpeakerProfiles((current) => current.map((profile) => profile.id === speaker ? { ...profile, ...patch } : profile));
    const linePatch = {};
    if ('voice' in patch) linePatch.voice = patch.voice;
    if ('gender' in patch) linePatch.gender = patch.gender;
    if (Object.keys(linePatch).length) {
      setSegments((current) => current.map((segment) => segment.speaker === speaker ? { ...segment, ...linePatch } : segment));
    }
    setDirty(true);
  }

  function addSpeaker() {
    const id = crypto.randomUUID();
    setSpeakerProfiles((current) => [...current, { id, name: `Nhân vật ${current.length + 1}`, voice: null, gender: null }]);
    setDirty(true);
  }

  function assignSpeaker(segment, next) {
    const speaker = speakersById.get(next);
    update(segment.id, { speaker: next, voice: speaker?.voice || '', gender: speaker?.gender || '' });
  }

  async function audition(segment) {
    if (!segment.translation?.trim()) return;
    const controller = new AbortController();
    previewRequest.current = controller;
    setPreviewing(segment.id);
    setError('');
    try {
      const speaker = speakersById.get(segment.speaker);
      const available = voices.filter((voice) => voice.available !== false);
      const gender = segment.gender || speaker?.gender;
      const voice = segment.voice || speaker?.voice || available.find((item) => item.gender === gender)?.id || available[0]?.id;
      if (!voice) throw new Error('Cần cài giọng tiếng Việt để nghe thử.');
      const result = await api.voicePreview({
        voice, text: segment.translation, rate: segment.rate, pitch: segment.pitch,
      }, controller.signal);
      setPreview({ id: segment.id, url: result });
    } catch (failure) {
      if (failure.name !== 'AbortError') setError(failure.message);
    } finally {
      previewRequest.current = null;
      setPreviewing(null);
    }
  }

  return <section className="card timeline-card">
    <div className="card-heading">
      <div className="heading-icon"><Captions size={19} /></div><h2>Bản dịch và dòng thời gian</h2>
      <button className="button secondary compact" type="button" onClick={() => save().catch(() => {})} disabled={!dirty || saving || busy}><Save size={15} /> {saving ? 'Đang lưu' : dirty ? 'Lưu chỉnh sửa' : 'Đã lưu'}</button>
    </div>
    {error && <p className="error-line" role="alert"><CircleAlert size={17} />{error}</p>}
    {!loaded && !error && <p className="empty-message"><LoaderCircle className="spin" size={17} /> Đang tải lời thoại</p>}
    {loaded && segments.length === 0 && <p className="empty-message">Không có câu thoại để chỉnh sửa.</p>}
    {loaded && segments.length > 0 && <>
      <details className="speaker-settings">
        <summary><Users size={17} /> Giọng đọc theo nhân vật <span>{speakerProfiles.length} người nói</span></summary>
        <div className="speaker-list">{speakerProfiles.map((speaker, index) => <div key={speaker.id}>
          <label><span>Tên nhân vật</span><input type="text" maxLength={120} value={speaker.name || ''} onChange={(event) => updateSpeaker(speaker.id, { name: event.target.value })} disabled={busy || saving} /></label>
          <label><span>Giới tính</span><select value={speaker.gender || ''} onChange={(event) => updateSpeaker(speaker.id, { gender: event.target.value || null })} disabled={busy || saving}><option value="">Chưa gán</option><option value="male">Nam</option><option value="female">Nữ</option></select></label>
          <label><span>Giọng đọc</span><VoiceField id={`speaker-voice-${index}`} voices={voices} value={speaker.voice || ''} onChange={(event) => updateSpeaker(speaker.id, { voice: event.target.value || null })} disabled={busy || saving} /></label>
        </div>)}</div>
        <button className="button quiet compact add-speaker" type="button" onClick={addSpeaker} disabled={busy || saving}><Plus size={15} /> Thêm nhân vật</button>
      </details>
      <div className="timeline-filters">
        <label><Search size={16} /><input type="search" placeholder="Tìm lời thoại hoặc nhân vật" value={search} onChange={(event) => { setSearch(event.target.value); setPage(0); }} aria-label="Tìm lời thoại hoặc nhân vật" /></label>
        <label><input type="checkbox" checked={warningOnly} onChange={(event) => { setWarningOnly(event.target.checked); setPage(0); }} /> Chỉ hiện câu cần kiểm tra</label>
      </div>
      {displayed.length === 0 && <p className="empty-message">Không tìm thấy lời thoại phù hợp.</p>}
      <ol className="timeline-list">{displayed.map((segment) => {
        const expanded = opened === segment.id;
        return <li key={segment.id} className="segment">
          <div className="segment-head">
            <button className="icon-button" onClick={() => seek(segment.start)} type="button" aria-label={`Đến vị trí ${displayTime(segment.start)}`} title="Đến vị trí trên video"><Play size={15} /></button>
            <span className="segment-time">{displayTime(segment.start)} – {displayTime(segment.end)}</span>
            {segment.speaker && <span className="speaker-chip">{speakersById.get(segment.speaker)?.name || segment.speaker}</span>}
            {segment.warning && <span className="warning-chip" title={segment.warning}><CircleAlert size={14} /> Cần kiểm tra</span>}
            <button className="button quiet compact segment-more" type="button" aria-expanded={expanded} onClick={() => setOpened(expanded ? null : segment.id)}>{expanded ? 'Thu gọn' : 'Chỉnh thời gian và giọng đọc'}</button>
          </div>
          <div className="segment-lines"><p>{segment.text}</p><textarea aria-label={`Bản dịch từ ${displayTime(segment.start)}`} value={segment.translation || ''} disabled={busy || saving} rows={2} onChange={(event) => update(segment.id, { translation: event.target.value })} /></div>
          {job.state === 'completed' && segment.spoken_translation && segment.spoken_translation !== segment.translation && <p className="spoken-translation">Đã đọc: {segment.spoken_translation}</p>}
          {expanded && <div className="segment-extra">
            <label><span>Bắt đầu (giây)</span><input type="number" min="0" step="0.001" value={Number.isFinite(segment.start) ? segment.start : ''} disabled={busy || saving} onChange={(event) => update(segment.id, { start: event.target.valueAsNumber })} /></label>
            <label><span>Kết thúc (giây)</span><input type="number" min="0.001" step="0.001" value={Number.isFinite(segment.end) ? segment.end : ''} disabled={busy || saving} onChange={(event) => update(segment.id, { end: event.target.valueAsNumber })} /></label>
            <label><span>Người nói</span><select value={segment.speaker} disabled={busy || saving} onChange={(event) => assignSpeaker(segment, event.target.value)}><option value="">Chưa gán</option>{speakerProfiles.map((speaker) => <option key={speaker.id} value={speaker.id}>{speaker.name || speaker.id}</option>)}</select></label>
            <label><span>Giọng đọc</span><VoiceField id={`voice-${segment.id}`} voices={voices} value={segment.voice} onChange={(event) => segment.speaker ? updateSpeaker(segment.speaker, { voice: event.target.value }) : update(segment.id, { voice: event.target.value })} disabled={busy || saving} /></label>
            <label><span>Tốc độ đọc</span><input type="number" min="0.5" max="2" step="0.05" value={Number.isFinite(segment.rate) ? segment.rate : ''} disabled={busy || saving} onChange={(event) => update(segment.id, { rate: event.target.valueAsNumber })} /></label>
            <label><span>Cao độ (bán âm)</span><input type="number" min="-12" max="12" step="1" value={Number.isFinite(segment.pitch) ? segment.pitch : ''} disabled={busy || saving} onChange={(event) => update(segment.id, { pitch: event.target.valueAsNumber })} /></label>
            <button className="button quiet compact" type="button" onClick={() => audition(segment)} disabled={busy || Boolean(previewing) || !segment.translation?.trim()}>{previewing === segment.id ? <LoaderCircle size={16} className="spin" /> : <Play size={16} />} Nghe thử giọng</button>
            {preview?.id === segment.id && <audio className="tts-preview" src={preview.url} autoPlay controls aria-label="Nghe thử giọng tiếng Việt" />}
            {segment.warning && <p className="segment-warning">{segment.warning}</p>}
          </div>}
        </li>;
      })}</ol>
      {pageCount > 1 && <div className="pagination"><button className="icon-button" disabled={displayedPage === 0} type="button" aria-label="Trang trước" onClick={() => setPage(displayedPage - 1)}><ChevronLeft size={19} /></button><span>Trang {displayedPage + 1} / {pageCount}</span><button className="icon-button" disabled={displayedPage === pageCount - 1} type="button" aria-label="Trang sau" onClick={() => setPage(displayedPage + 1)}><ChevronRight size={19} /></button></div>}
    </>}
  </section>;
}
