import { Activity, Cpu, HardDrive, Languages, Monitor, Volume2, Waves } from 'lucide-react';
import { Dashboard, ServerUnavailable } from '../../src/components/shell.jsx';
import { Refresh } from '../../src/components/refresh.jsx';
import { CardHeading } from '../../src/components/shared.jsx';
import { requireSession, serverApi } from '../../src/server-api.js';

export const metadata = { title: 'Hệ thống' };

function Status({ value }) {
  const label = value == null ? 'Chưa xác định' : value ? 'Sẵn sàng' : 'Chưa sẵn sàng';
  return <span className={value == null ? '' : value ? 'ready' : 'unavailable'}>{label}</span>;
}

export default async function System() {
  const user = await requireSession();
  if (!user) return <ServerUnavailable />;
  const result = await serverApi('/health');
  const health = result.data;
  const free = health?.disk?.free_bytes;
  return <Dashboard path="/system" user={user}>
    <div className="page-heading"><div><h1>Hệ thống</h1><p>Kiểm tra thư viện và mô hình AI trên máy chủ.</p></div></div>
    <section className="card system-card">
      <CardHeading icon={Monitor} title="Môi trường xử lý"><Refresh /></CardHeading>
      {!result.ok ? <p className="empty-message">Chưa thể đọc trạng thái máy chủ.</p> : <ul className="system-list">
        <li><Monitor size={19} /><strong>FFmpeg</strong><Status value={health.ffmpeg} /></li>
        <li><Activity size={19} /><strong>FFprobe</strong><Status value={health.ffprobe} /></li>
        {health.gpu && <li><Cpu size={19} /><strong>Thiết bị xử lý</strong><span>{health.gpu.available ? health.gpu.name || 'GPU NVIDIA (CUDA)' : 'CPU'}</span></li>}
        {Number.isFinite(free) && <li><HardDrive size={19} /><strong>Dung lượng trống</strong><span>{(free / 1024 ** 3).toLocaleString('vi-VN', { maximumFractionDigits: 1 })} GiB</span></li>}
        <li><Languages size={19} /><strong>Ollama Qwen</strong>{health.ollama?.installed ? <span className="ready">{health.ollama.model}</span> : <Status value={health.ollama?.installed} />}</li>
        <li><Waves size={19} /><strong>Tách âm thanh bằng AI</strong><Status value={health.separation} /></li>
        <li><Volume2 size={19} /><strong>Phân biệt người nói</strong><Status value={health.diarization} /></li>
      </ul>}
    </section>
  </Dashboard>;
}
