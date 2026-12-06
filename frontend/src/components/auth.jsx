'use client';

import { useState } from 'react';
import { useRouter } from 'next/navigation';
import { ArrowRight, CircleAlert, LogOut } from 'lucide-react';
import { api } from '../api.js';

export function AuthForm({ register }) {
  const router = useRouter();
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  async function submit(event) {
    event.preventDefault();
    setBusy(true);
    setError('');
    try {
      await api.auth(register ? 'register' : 'login', { email: email.trim(), password });
      router.replace('/');
      router.refresh();
    } catch (failure) {
      setError(failure.message);
    } finally {
      setBusy(false);
    }
  }

  return <form className="auth-form" onSubmit={submit}>
    <label><span>Email</span><input type="email" name="email" autoComplete="email" required maxLength={254} value={email} onChange={(event) => setEmail(event.target.value)} /></label>
    <label><span>Mật khẩu</span><input type="password" name="password" autoComplete={register ? 'new-password' : 'current-password'} required minLength={register ? 12 : undefined} maxLength={256} value={password} onChange={(event) => setPassword(event.target.value)} /></label>
    {register && <p className="auth-hint">Dùng mật khẩu có ít nhất 12 ký tự.</p>}
    {error && <p className="error-line" role="alert"><CircleAlert size={17} /> {error}</p>}
    <button className="button primary" type="submit" disabled={busy}>{busy ? 'Đang gửi…' : register ? 'Tạo tài khoản' : 'Đăng nhập'} <ArrowRight size={16} /></button>
  </form>;
}

export function Logout() {
  const router = useRouter();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function logout() {
    setBusy(true);
    setError('');
    try {
      await api.logout();
      router.replace('/login');
      router.refresh();
    } catch (failure) {
      setBusy(false);
      setError(failure.message);
    }
  }
  return <div className="logout-wrap">
    <button className="icon-button" type="button" title="Đăng xuất" aria-label="Đăng xuất" disabled={busy} onClick={logout}><LogOut size={17} /></button>
    {error && <p role="alert" className="error-line logout-error">{error}</p>}
  </div>;
}
