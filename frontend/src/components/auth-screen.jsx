import Link from 'next/link';
import { redirect } from 'next/navigation';
import { Brand } from './shell.jsx';
import { AuthForm } from './auth.jsx';
import { session } from '../server-api.js';

export default async function AuthScreen({ register = false }) {
  const result = await session();
  if (result.ok) redirect('/');
  return <main className="auth-page">
    <section className="auth-panel">
      <Brand />
      <h1>{register ? 'Tạo tài khoản' : 'Đăng nhập'}</h1>
      <p>{register ? 'Đăng ký để quản lý video và bản dịch của bạn.' : 'Mở không gian làm việc và các video của bạn.'}</p>
      {result.status === 503 && <p className="error-line" role="status">Dịch vụ xác thực đang ngoại tuyến.</p>}
      <AuthForm register={register} />
      <p className="auth-switch">{register ? 'Đã có tài khoản?' : 'Chưa có tài khoản?'} <Link href={register ? '/login' : '/register'}>{register ? 'Đăng nhập' : 'Đăng ký'}</Link></p>
    </section>
  </main>;
}
