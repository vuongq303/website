export class RequestError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

export function errorDescription(detail, fallback) {
  if (Array.isArray(detail)) return detail.map((item) => item.msg).join(' · ') || fallback;
  return typeof detail === 'string' && detail ? detail : fallback;
}

export async function request(path, { method = 'GET', body, signal, raw = false } = {}) {
  let response;
  try {
    response = await fetch(path, {
      method, signal, cache: 'no-store',
      headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (error) {
    if (error.name === 'AbortError') throw error;
    throw new RequestError('Không kết nối được với máy chủ VietDub.');
  }
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}));
    throw new RequestError(errorDescription(payload.detail, `Yêu cầu thất bại (HTTP ${response.status}).`), response.status);
  }
  return raw ? response : response.json();
}
