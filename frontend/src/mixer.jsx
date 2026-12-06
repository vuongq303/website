import React, { useEffect, useRef, useState } from 'react';
import { AudioLines, Download, Headphones, Mic, Music2, Pause, Play, Volume2, VolumeX, Waves } from 'lucide-react';
import { downloadUrl } from './api.js';

const TRACKS = [
  { key: 'dialogue', name: 'Lời thoại gốc', icon: Mic },
  { key: 'music', name: 'Nhạc nền', icon: Music2 },
  { key: 'effects', name: 'Hiệu ứng môi trường', icon: Waves },
  { key: 'translated', name: 'Lời thoại tiếng Việt', icon: AudioLines },
];

export function Mixer({ files, levels, setLevels }) {
  const elements = useRef({});
  const graph = useRef(null);
  const previous = useRef({});
  const position = useRef(0);
  const [playing, setPlaying] = useState(false);
  const [solo, setSolo] = useState(null);
  const [error, setError] = useState('');
  const available = TRACKS.filter(({ key }) => files[key]);
  const master = available[0]?.key;
  const revision = available.map(({ key }) => files[key]).join('|');

  useEffect(() => {
    setPlaying(false);
    position.current = 0;
    return () => {
      if (graph.current) {
        graph.current.context.close().catch(() => {});
        graph.current = null;
      }
    };
  }, [revision]);

  useEffect(() => {
    if (graph.current) {
      for (const key of Object.keys(graph.current.gains)) {
        graph.current.gains[key].gain.setTargetAtTime(
          solo ? Number(solo === key) : levels[key] / 100,
          graph.current.context.currentTime,
          0.025,
        );
      }
    }
  }, [levels, solo]);

  function initialize(audition) {
    if (!graph.current) {
      const AudioContextConstructor = window.AudioContext || window.webkitAudioContext;
      const context = new AudioContextConstructor();
      const limiter = context.createDynamicsCompressor();
      limiter.threshold.value = -4;
      limiter.knee.value = 0;
      limiter.ratio.value = 20;
      limiter.attack.value = 0.003;
      limiter.release.value = 0.15;
      limiter.connect(context.destination);
      const gains = {};
      for (const [key, element] of Object.entries(elements.current)) {
        if (!element) continue;
        const source = context.createMediaElementSource(element);
        const gain = context.createGain();
        gain.gain.value = audition ? Number(audition === key) : levels[key] / 100;
        source.connect(gain).connect(limiter);
        gains[key] = gain;
      }
      graph.current = { context, gains };
    }
    return graph.current.context.resume();
  }

  function stop() {
    position.current = elements.current[master]?.currentTime || 0;
    Object.values(elements.current).forEach((element) => element?.pause());
    setPlaying(false);
  }

  async function play(audition = null) {
    setError('');
    setSolo(audition);
    try {
      await initialize(audition);
      if (playing) return;
      const audioElements = Object.values(elements.current).filter(Boolean);
      for (const element of audioElements) element.currentTime = position.current;
      await Promise.all(audioElements.map((element) => element.play()));
      const masterTime = elements.current[master]?.currentTime || 0;
      for (const element of audioElements) {
        if (Math.abs(masterTime - element.currentTime) > 0.15) element.currentTime = masterTime;
      }
      setPlaying(true);
    } catch {
      stop();
      setError('Trình duyệt không phát được một hoặc nhiều đường âm thanh. Bạn vẫn có thể tải tệp xuống.');
    }
  }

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
      <button type="button" className="button quiet compact" onClick={() => playing ? stop() : play()} disabled={available.length === 0}>{playing ? <Pause size={16} /> : <Play size={16} />} {playing ? 'Tạm dừng' : 'Nghe bản trộn'}</button>
    </div>
    {error && <p role="alert" className="error-line">{error}</p>}
    <div className="mixer-rows" key={revision}>
      {TRACKS.map(({ key, name, icon: Icon }) => {
        const exists = Boolean(files[key]);
        const level = levels[key];
        return <div className={`mixer-row${exists ? '' : ' unavailable-track'}`} key={key}>
          {exists && <audio ref={(element) => { elements.current[key] = element; }} src={files[key]} preload="metadata" onEnded={() => { if (key === master) { stop(); position.current = 0; } }} />}
          <span className="track-icon"><Icon size={18} /></span>
          <div className="track-name"><strong>{name}</strong>{!exists && <small>Chưa có đường âm thanh</small>}</div>
          <button type="button" className="icon-button" aria-label={level ? `Tắt tiếng ${name}` : `Bật tiếng ${name}`} title={level ? 'Tắt tiếng' : 'Bật tiếng'} aria-pressed={level === 0} onClick={() => mute(key)} >{level ? <Volume2 size={17} /> : <VolumeX size={17} />}</button>
          <input type="range" min="0" max="150" value={level} aria-label={`Âm lượng ${name}`} style={{ '--slider-value': `${level / 1.5}%` }} onChange={(event) => adjust(key, Number(event.target.value))} />
          <output>{level}%</output>
          <button type="button" className={`icon-button${solo === key ? ' listening' : ''}`} title="Nghe riêng" aria-label={`Nghe riêng ${name}`} aria-pressed={solo === key} onClick={() => play(solo === key ? null : key)} disabled={!exists}><Headphones size={17} /></button>
          {exists ? <a className="icon-button" aria-label={`Tải ${name}`} title="Tải tệp WAV" href={downloadUrl(files[key])}><Download size={17} /></a> : <span className="icon-button" />}
        </div>;
      })}
    </div>
  </section>;
}
