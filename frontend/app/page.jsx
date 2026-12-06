import { Dashboard, Hero, ServerUnavailable } from '../src/components/shell.jsx';
import Workspace from '../src/components/workspace.jsx';
import Jobs from '../src/components/jobs.jsx';
import { requireSession, serverApi } from '../src/server-api.js';

export default async function Home({ searchParams }) {
  const user = await requireSession();
  if (!user) return <ServerUnavailable />;
  const { job } = await searchParams;
  const id = typeof job === 'string' && /^[a-f0-9]{32}$/.test(job) ? job : null;
  const [health, voices, jobs, selected] = await Promise.all([
    serverApi('/health'), serverApi('/voices'), serverApi('/jobs'), id ? serverApi(`/jobs/${id}`) : null,
  ]);
  return <Dashboard path="/" user={user}>
    <Hero />
    {job && !selected?.ok && <p className="feed-note" role="status">Không thể mở tác vụ này.</p>}
    {jobs.ok ? <>
      <Workspace key={selected?.data?.id ?? 'new'} userId={user.id} initialJob={selected?.data ?? null} health={health.data} voices={voices.data?.voices || []} />
      <Jobs initialJobs={jobs.data?.jobs || []} />
    </> : <p className="feed-note" role="status">Chưa thể đọc hàng đợi. Hãy tải lại trang.</p>}
  </Dashboard>;
}
