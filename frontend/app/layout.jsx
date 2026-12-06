import '../src/style.css';

export const metadata = {
  title: { default: 'VietDub · AI Video Translator', template: '%s · VietDub' },
  description: 'Dịch và lồng tiếng video bằng tài nguyên AI trên máy chủ VietDub.',
  icons: { icon: '/favicon.svg' },
};

export default function RootLayout({ children }) {
  return <html lang="vi"><body>{children}</body></html>;
}
