const STATES = {
  draft: 'Bản nháp', queued: 'Đang chờ', running: 'Đang xử lý', paused: 'Đã tạm dừng',
  review: 'Chờ duyệt', completed: 'Hoàn tất', cancelled: 'Đã hủy', failed: 'Có lỗi',
};
const dateFormat = new Intl.DateTimeFormat('vi-VN', { dateStyle: 'short', timeStyle: 'short', timeZone: 'Asia/Ho_Chi_Minh' });

export function timeLabel(seconds) {
  if (!Number.isFinite(seconds)) return '—';
  const total = Math.floor(seconds);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor(total / 60) % 60;
  const remainder = total % 60;
  return [hours > 0 ? hours : null, String(minutes).padStart(2, '0'), String(remainder).padStart(2, '0')].filter((part) => part !== null).join(':');
}

export function dateLabel(value) {
  if (!value) return '—';
  const date = new Date(typeof value === 'number' && value < 1e12 ? value * 1000 : value);
  return Number.isNaN(date.valueOf()) ? '—' : dateFormat.format(date);
}

function stateLabel(job) {
  return STATES[job.state] || job.state;
}

export function StatePill({ job }) {
  return <span className={`state-pill state-${job.state}`}><i />{stateLabel(job)}</span>;
}

export function CardHeading({ icon: Icon, title, children }) {
  return <div className="card-heading"><div className="heading-icon"><Icon size={19} /></div><h2>{title}</h2>{children}</div>;
}
