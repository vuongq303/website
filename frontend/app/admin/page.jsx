import { redirect } from 'next/navigation';
import { Activity, Cpu, Database, HardDrive, Hourglass, Layers, ListMusic, Server } from 'lucide-react';
import { Dashboard, ServerUnavailable } from '../../src/components/shell.jsx';
import { Refresh } from '../../src/components/refresh.jsx';
import { CardHeading, StatePill, timeLabel } from '../../src/components/shared.jsx';
import { requireSession, serverApi } from '../../src/server-api.js';

export const metadata = { title: 'Quản trị' };
const number = new Intl.NumberFormat('vi-VN', { maximumFractionDigits: 1 });
const modelLabels = { asr: 'Nhận diện lời thoại', translation: 'Dịch lời thoại', tts: 'Tạo giọng nói', diarization: 'Phân biệt người nói', separation: 'Tách âm thanh' };
const workerStates = { ready: 'Sẵn sàng', online: 'Đang hoạt động', offline: 'Ngoại tuyến', unknown: 'Chưa xác định' };
const modelStates = { ready: 'Sẵn sàng', available: 'Sẵn sàng', installed: 'Đã cài', missing: 'Chưa cài', unavailable: 'Chưa sẵn sàng', disabled: 'Đã tắt', unknown: 'Chưa xác định' };

function byteLabel(bytes) {
  return Number.isFinite(bytes) ? `${number.format(bytes / 1024 ** 3)} GiB` : '—';
}

function Metric({ icon: Icon, title, value, detail }) {
  return <div className="card metric">
    <CardHeading icon={Icon} title={title} />
    <strong className="metric-value">{Number.isFinite(value) ? `${number.format(value)}%` : '—'}</strong>
    {Number.isFinite(value) && <progress max={100} value={Math.min(100, Math.max(0, value))} aria-label={title} />}
    {detail && <small>{detail}</small>}
  </div>;
}

function JobQueue({ icon, title, jobs = [] }) {
  return <section className="card">
    <CardHeading icon={icon} title={title}><span className="state-pill">{jobs.length}</span></CardHeading>
    {jobs.length ? <ul className="system-list admin-jobs">{jobs.map((job) => <li key={job.id}>
      <strong title={job.name || job.id}>{job.name || job.id}</strong>
      <span>{Number.isFinite(job.queue_position) ? `#${job.queue_position}` : timeLabel(job.elapsed_seconds)}</span>
      <StatePill job={job} />
    </li>)}</ul> : <p className="empty-message">Không có tác vụ.</p>}
  </section>;
}

export default async function Admin() {
  const user = await requireSession();
  if (!user) return <ServerUnavailable />;
  if (user.role !== 'admin') redirect('/');
  const result = await serverApi('/admin/resources');
  const resource = result.data;
  const cpu = resource?.cpu;
  const memory = resource?.memory;
  const disk = resource?.disk;
  const gpu = resource?.gpu;
  return <Dashboard path="/admin" user={user}>
    <div className="page-heading"><div><h1>Quản trị máy chủ</h1><p>Theo dõi tài nguyên, worker và hàng đợi xử lý.</p></div><Refresh interval={10000} /></div>
    {!result.ok ? <p className="feed-note">Chưa thể đọc dữ liệu tài nguyên.</p> : <>
      <div className="metric-grid">
        <Metric title="CPU" icon={Cpu} value={cpu?.usage_percent} detail={cpu?.logical_cores ? `${cpu.logical_cores} luồng logic` : null} />
        <Metric title="RAM" icon={Database} value={memory?.usage_percent} detail={`${byteLabel(memory?.used_bytes)} / ${byteLabel(memory?.total_bytes)}`} />
        <Metric title="Ổ đĩa" icon={HardDrive} value={disk?.usage_percent} detail={`${byteLabel(disk?.free_bytes)} còn trống`} />
        <Metric title="GPU" icon={Activity} value={gpu?.devices?.[0]?.usage_percent} detail={gpu?.available ? gpu.devices[0]?.name || gpu.name : 'Đang dùng CPU'} />
      </div>
      <div className="admin-grid">
        <section className="card">
          <CardHeading icon={Layers} title="Thiết bị GPU" />
          {gpu?.devices?.length ? <ul className="system-list gpu-list">{gpu.devices.map((device) => <li key={device.index}>
            <div><strong>{device.name}</strong><small>VRAM {byteLabel(device.memory_used_bytes)} / {byteLabel(device.memory_total_bytes)}</small></div>
            <span>{Number.isFinite(device.usage_percent) ? `${number.format(device.usage_percent)}%` : '—'}</span>
            <span>{Number.isFinite(device.temperature_c) ? `${number.format(device.temperature_c)} °C` : '—'}</span>
          </li>)}</ul> : <p className="empty-message">Máy chủ không có GPU NVIDIA sẵn sàng.</p>}
        </section>
        <section className="card">
          <CardHeading icon={Server} title="Worker Celery" />
          {resource.workers?.length ? <ul className="system-list admin-jobs">{resource.workers.map((worker) => <li key={worker.name}>
            <strong title={worker.name}>{worker.name}</strong><span>{workerStates[worker.status] || worker.status || '—'}</span>
            <span>{worker.active ?? '—'} / {worker.concurrency ?? '—'}</span>
          </li>)}</ul> : <p className="empty-message">Chưa thấy worker kết nối.</p>}
        </section>
        <JobQueue icon={Activity} title="Tác vụ đang chạy" jobs={resource.running} />
        <JobQueue icon={Hourglass} title="Tác vụ đang chờ" jobs={resource.queued} />
        <section className="card span-grid">
          <CardHeading icon={ListMusic} title="Mô hình AI" />
          <ul className="system-list admin-jobs">{Object.entries(modelLabels).map(([key, label]) => {
            const model = resource.models?.[key];
            return <li key={key}><strong>{label}</strong><span>{model?.name || '—'}</span><span>{modelStates[model?.status] || model?.status || 'Chưa xác định'}</span></li>;
          })}</ul>
        </section>
      </div>
    </>}
  </Dashboard>;
}
