import Link from 'next/link';
import { Activity, AudioLines, ChevronRight, Clapperboard, History, Monitor, Settings2, ShieldCheck, Sparkles } from 'lucide-react';
import { Logout } from './auth.jsx';

const NAV = [
  { href: '/', label: 'Không gian làm việc', icon: Clapperboard },
  { href: '/history', label: 'Lịch sử xử lý', icon: History },
  { href: '/system', label: 'Hệ thống', icon: Settings2 },
  { href: '/admin', label: 'Quản trị', icon: Activity, admin: true },
];
const DECORATIVE_BARS = [3, 4, 7, 15, 10, 6, 16, 28, 18, 11, 22, 36, 46, 26, 17, 31, 53, 67, 47, 25, 41, 60, 76, 58, 27, 38, 66, 52, 31, 14, 26, 38, 22, 10, 16, 23, 13, 8, 5, 3];

export function Brand() {
  return <Link className="brand" href="/" aria-label="VietDub, trang chủ">
    <span className="brand-icon"><AudioLines size={24} strokeWidth={2.3} /></span>
    <span><strong>VietDub<span className="brand-period">.</span></strong><small>AI Video Translator</small></span>
  </Link>;
}

export function Hero() {
  return <section className="hero">
    <div className="hero-copy">
      <div className="hero-tag"><Sparkles size={13} /> AI VIDEO TRANSLATOR</div>
      <h1>Dịch &amp; lồng tiếng video</h1>
      <p>Chuyển lời thoại trong video sang tiếng Việt bằng AI chạy trên máy chủ.</p>
    </div>
    <div className="hero-wave" aria-hidden="true">{DECORATIVE_BARS.map((height, index) => <i key={index} style={{ '--height': `${height}px`, '--strength': 0.13 + height / 110 }} />)}</div>
  </section>;
}

export function Dashboard({ path, user, children }) {
  return <div className="app-shell">
    <aside className="sidebar">
      <Brand />
      <nav aria-label="Điều hướng chính" className="navigation">
        {NAV.filter((item) => !item.admin || user.role === 'admin').map(({ href, label, icon: Icon }) => (
          <Link key={href} href={href} className={path === href ? 'nav-button active' : 'nav-button'} aria-current={path === href ? 'page' : undefined}>
            <Icon size={19} strokeWidth={1.8} /><span>{label}</span>
          </Link>
        ))}
      </nav>
      <div className="sidebar-bottom">
        <div className="sidebar-status">
          <span className="sidebar-status-icon"><Monitor size={17} /></span>
          <span><strong>Máy chủ VietDub</strong><small><i className="live-dot" /> Đã đăng nhập</small></span>
        </div>
      </div>
    </aside>
    <div className="app-main">
      <header className="topbar">
        <span className="topbar-path"><Clapperboard size={17} /> <span>VietDub</span><ChevronRight size={14} /><strong>{NAV.find((item) => item.href === path)?.label}</strong></span>
        <div className="topbar-account"><span className="local-chip"><ShieldCheck size={15} /> Xử lý trên máy chủ</span><span className="account-email" title={user.email}>{user.email}</span><Logout /></div>
      </header>
      <main className="content">
        {children}
        <footer className="page-footer"><span>VietDub</span></footer>
      </main>
    </div>
  </div>;
}

export function ServerUnavailable() {
  return <main className="auth-page">
    <div className="auth-panel">
      <Brand />
      <h1>Máy chủ chưa sẵn sàng</h1>
      <p>Không thể kết nối với dịch vụ xử lý. Hãy thử lại sau.</p>
      <a className="button primary" href="/">Tải lại</a>
    </div>
  </main>;
}
