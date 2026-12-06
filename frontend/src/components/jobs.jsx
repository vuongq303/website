'use client';

import Link from 'next/link';
import { ChevronRight, Film, FolderOpen, ListMusic } from 'lucide-react';
import { useJobsFeed } from './feed.js';
import { CardHeading, dateLabel, StatePill } from './shared.jsx';

export default function Jobs({ initialJobs, history = false }) {
  const { connection, jobs } = useJobsFeed(initialJobs);

  return <section className="card jobs-card">
    <CardHeading icon={ListMusic} title={history ? 'Tất cả tác vụ' : 'Tác vụ gần đây'}>
      {!history && jobs.length > 0 && <Link className="button quiet compact" href="/history">Xem tất cả <ChevronRight size={16} /></Link>}
    </CardHeading>
    {connection === 'reconnecting' && <p className="feed-note" role="status">Đang kết nối lại với hàng đợi.</p>}
    {jobs.length === 0 ? <div className="empty-jobs">
      <span className="empty-icon"><FolderOpen size={24} strokeWidth={1.65} /></span>
      <div><strong>Chưa có tác vụ nào</strong><p>Video bạn tải lên sẽ xuất hiện tại đây.</p></div>
    </div> : <ul className="jobs-list">
      {(history ? jobs : jobs.slice(0, 5)).map((job) => <li key={job.id}>
        <Link href={`/?job=${job.id}`} prefetch={false}>
          <span className="recent-icon"><Film size={18} /></span>
          <span className="recent-name"><strong title={job.name}>{job.name}</strong><small>{dateLabel(job.created_at)}{Number.isFinite(job.queue_position) ? ` · Hàng đợi ${job.queue_position}` : ''}</small></span>
          <StatePill job={job} /><ChevronRight size={17} />
        </Link>
      </li>)}
    </ul>}
  </section>;
}
