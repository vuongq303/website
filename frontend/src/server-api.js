import { cache } from 'react';
import { cookies } from 'next/headers';
import { redirect } from 'next/navigation';

const base = process.env.API_INTERNAL_URL || 'http://api:8000';

export async function serverApi(path) {
  const cookie = (await cookies()).toString();
  try {
    const response = await fetch(`${base.replace(/\/$/, '')}/api${path}`, {
      cache: 'no-store',
      headers: { Accept: 'application/json', ...(cookie ? { Cookie: cookie } : {}) },
      signal: AbortSignal.timeout(8000),
    });
    if (!response.ok) return { ok: false, status: response.status };
    return { ok: true, data: await response.json() };
  } catch {
    return { ok: false, status: 503 };
  }
}

export const session = cache(() => serverApi('/me'));

export async function requireSession() {
  const result = await session();
  if (result.status === 401 || result.status === 403) redirect('/login');
  if (!result.ok) return null;
  return result.data;
}
