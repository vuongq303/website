'use client';

import { useEffect, useState } from 'react';
import { useRouter } from 'next/navigation';

export function useEventFeed(url, event, apply, setConnection) {
  const router = useRouter();
  useEffect(() => {
    if (!url) return;
    const source = new EventSource(url);
    const receive = (message) => {
      try {
        apply(JSON.parse(message.data));
      } catch {
        setConnection?.('reconnecting');
      }
    };
    source.addEventListener(event, receive);
    source.addEventListener('session-expired', () => {
      source.close();
      router.replace('/login');
      router.refresh();
    });
    source.onopen = () => setConnection?.('live');
    source.onerror = () => setConnection?.('reconnecting');
    return () => source.close();
  }, [url, event, apply, setConnection, router]);
}

export function useJobsFeed(initialJobs) {
  const [jobs, setJobs] = useState(initialJobs);
  const [connection, setConnection] = useState('connecting');
  useEventFeed('/api/events', 'jobs', setJobs, setConnection);
  return { jobs: jobs?.jobs || jobs || [], connection };
}
