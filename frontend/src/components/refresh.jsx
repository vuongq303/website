'use client';

import { useEffect, useTransition } from 'react';
import { useRouter } from 'next/navigation';
import { RefreshCw } from 'lucide-react';

export function Refresh({ interval }) {
  const router = useRouter();
  const [pending, startTransition] = useTransition();
  useEffect(() => {
    if (!interval) return;
    const timer = setInterval(() => {
      if (document.visibilityState === 'visible') router.refresh();
    }, interval);
    return () => clearInterval(timer);
  }, [interval, router]);
  return <button className="button quiet compact" type="button" disabled={pending} onClick={() => startTransition(() => router.refresh())}><RefreshCw size={16} className={pending ? 'spin' : ''} /> Làm mới</button>;
}
