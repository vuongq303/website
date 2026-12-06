'use client';

import { useRef, useState } from 'react';
import { AudioLines, Download, Headphones, Mic, Music2, Volume2, VolumeX, Waves } from 'lucide-react';
import { downloadUrl } from './api.js';

const TRACKS = [
  { key: 'dialogue', name: 'Lời thoại gốc', icon: Mic },
  { key: 'music', name: 'Nhạc nền', icon: Music2 },
  { key: 'effects', name: 'Hiệu ứng môi trường', icon: Waves },
  { key: 'translated', name: 'Lời thoại tiếng Việt', icon: AudioLines },
];

export function Mixer({ files, levels, setLevels }) {
  const [selected, setSelected] = useState(null);
  const previous = useRef({});
  const audioSource = files[selected];

  function adjust(key, value) {
    setLevels((current) => ({ ...current, [key]: value }));
  }

  function mute(key) {
    if (levels[key] > 0) {
      previous.current[key] = levels[key];
      adjust(key, 0);
    } else {
      adjust(key, previous.current[key] ?? 100);
    }
  }

  return <section className="card mixer-card">
    <div className="card-heading">
      <div className="heading-icon"><AudioLines size={19} /></div><h2>Bộ trộn âm thanh</h2>
      {files.mixed && <button type="button" className="button quiet compact" aria-pressed={selected === 'mixed'} onClick={() => setSelected(selected === 'mixed' ? null : 'mixed')}><Headphones size={16} /> Nghe tệp đã trộn</button>}
    </div>
    <div className="mixer-rows">
      {TRACKS.map(({ key, name, icon: Icon }) => {
        const exists = Boolean(files[key]);
        const level = levels[key];
        return <div className={`mixer-row${exists ? '' : ' unavailable-track'}`} key={key}>
          <span className="track-icon"><Icon size={18} /></span>
          <div className="track-name"><strong>{name}</strong>{!exists && <small>Chưa có đường âm thanh</small>}</div>
          <button type="button" className="icon-button" aria-label={level ? `Tắt tiếng ${name} khi xuất` : `Bật tiếng ${name} khi xuất`} title={level ? 'Tắt tiếng khi xuất' : 'Bật tiếng khi xuất'} aria-pressed={level === 0} onClick={() => mute(key)}>{level ? <Volume2 size={17} /> : <VolumeX size={17} />}</button>
          <input type="range" min="0" max="150" value={level} aria-label={`Âm lượng ${name}`} style={{ '--slider-value': `${level / 1.5}%` }} onChange={(event) => adjust(key, Number(event.target.value))} />
          <output>{level}%</output>
          <button type="button" className={`icon-button${selected === key ? ' listening' : ''}`} title="Nghe riêng" aria-label={`Nghe riêng ${name}`} aria-pressed={selected === key} onClick={() => setSelected(selected === key ? null : key)} disabled={!exists}><Headphones size={17} /></button>
          {exists ? <a className="icon-button" aria-label={`Tải ${name}`} title="Tải tệp WAV" href={downloadUrl(files[key])}><Download size={17} /></a> : <span className="icon-button" />}
        </div>;
      })}
    </div>
    {audioSource && <audio key={selected} className="mixer-audio" controls autoPlay preload="metadata" src={audioSource} aria-label={selected === 'mixed' ? 'Tệp âm thanh đã trộn' : TRACKS.find((track) => track.key === selected)?.name} />}
  </section>;
}
