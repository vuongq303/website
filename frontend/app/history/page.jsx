import Link from 'next/link';
import { Plus } from 'lucide-react';
import { Dashboard, ServerUnavailable } from '../../src/components/shell.jsx';
import Jobs from '../../src/components/jobs.jsx';
import { requireSession, serverApi } from '../../src/server-api.js';

export const metadata = { title: 'Lịch sử xử lý' };

export default async function History() {
  const user = await requireSession();
  if (!user) return <ServerUnavailable />;
  const result = await serverApi('/jobs');
  return <Dashboard path="/history" user={user}>
    <div className="page-heading"><div><h1>Lịch sử xử lý</h1><p>Xem trạng thái và mở lại video đã tải lên.</p></div><Link className="button primary" href="/"><Plus size={17} /> Video mới</Link></div>
    {result.ok ? <Jobs initialJobs={result.data.jobs} history /> : <p className="feed-note">Chưa thể đọc hàng đợi. Hãy tải lại trang.</p>}
  </Dashboard>;
}
