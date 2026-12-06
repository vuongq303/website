async function errorMessage(response) {
  const data = await response.json().catch(() => ({}));
  const detail = data.detail ?? data.message;
  if (Array.isArray(detail)) {
    return detail.map((error) => error.msg).join(' · ') || 'Dữ liệu không hợp lệ.';
  }
  return detail || `Yêu cầu thất bại (HTTP ${response.status}).`;
}

class RequestError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

export async function request(path, { method = 'GET', body, signal, responseType = 'json' } = {}) {
  let response;
  try {
    response = await fetch(`/api${path}`, {
      method, signal, cache: 'no-store',
      headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (error) {
    if (error.name === 'AbortError') throw error;
    throw new RequestError('Không kết nối được với máy chủ VietDub.');
  }
  if (!response.ok) throw new RequestError(await errorMessage(response), response.status);
  return responseType === 'raw' ? response : response.json();
}

const DEFAULT_CHUNK_SIZE = 8 * 1024 * 1024;

function cacheUpload(key, id) {
  try {
    if (id) localStorage.setItem(key, id);
    else localStorage.removeItem(key);
  } catch {
    // Upload remains usable when browser storage is unavailable.
  }
}

function cachedUpload(key) {
  try { return localStorage.getItem(key); } catch { return null; }
}

function sendChunk(id, offset, chunk, { signal, onBytes }) {
  return new Promise((resolve, reject) => {
    signal.throwIfAborted();
    const xhr = new XMLHttpRequest();
    const cancel = () => xhr.abort();
    xhr.open('PUT', `/api/uploads/${id}`);
    xhr.responseType = 'json';
    xhr.setRequestHeader('Upload-Offset', String(offset));
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.upload.onprogress = (event) => onBytes(offset + event.loaded);
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) resolve(xhr.response);
      else reject(new RequestError(xhr.response?.detail || `Không thể tải phần video (HTTP ${xhr.status}).`, xhr.status));
    };
    xhr.onerror = () => reject(new RequestError('Mất kết nối khi tải video lên.'));
    xhr.onabort = () => reject(new DOMException('Đã dừng tải lên.', 'AbortError'));
    xhr.onloadend = () => signal.removeEventListener('abort', cancel);
    signal.addEventListener('abort', cancel, { once: true });
    xhr.send(chunk);
  });
}

async function probeUpload(id, signal) {
  const response = await request(`/uploads/${id}`, { method: 'HEAD', responseType: 'raw', signal });
  return {
    id,
    size: Number(response.headers.get('Upload-Length')),
    offset: Number(response.headers.get('Upload-Offset')),
    chunk_size: Number(response.headers.get('Upload-Chunk-Size')) || DEFAULT_CHUNK_SIZE,
  };
}

export async function upload(file, userId, { onBytes, signal }) {
  const resumeKey = `vietdub-upload:${JSON.stringify([userId, file.name, file.size, file.lastModified])}`;
  const previous = cachedUpload(resumeKey);
  let uploadInfo;
  if (previous) {
    try {
      const resumed = await probeUpload(previous, signal);
      if (resumed.size === file.size) uploadInfo = resumed;
    } catch (error) {
      if (![404, 410].includes(error.status)) throw error;
    }
  }
  if (!uploadInfo) {
    uploadInfo = await request('/uploads', { method: 'POST', body: { filename: file.name, size: file.size }, signal });
    cacheUpload(resumeKey, uploadInfo.id);
  }
  const { id, chunk_size: chunkSize = DEFAULT_CHUNK_SIZE } = uploadInfo;
  let { offset } = uploadInfo;
  let nudges = 0;
  while (offset < file.size) {
    onBytes(offset);
    const chunk = file.slice(offset, Math.min(file.size, offset + Math.min(chunkSize, DEFAULT_CHUNK_SIZE)));
    try {
      const result = await sendChunk(id, offset, chunk, { signal, onBytes });
      if (!Number.isSafeInteger(result?.offset) || result.offset <= offset || result.offset > file.size) {
        throw new RequestError('Máy chủ trả về vị trí tải lên không hợp lệ.');
      }
      offset = result.offset;
      nudges = 0;
    } catch (error) {
      if (signal.aborted || error.status === 403 || error.status === 413 || nudges >= 2) throw error;
      nudges += 1;
      // Recover the durable offset if the chunk reached the server before the request failed.
      const verified = await probeUpload(id, signal);
      offset = verified.offset;
    }
  }
  onBytes(file.size);
  const job = await request(`/uploads/${id}/complete`, { method: 'POST', signal });
  cacheUpload(resumeKey, null);
  return job;
}

function delay(milliseconds, signal) {
  return new Promise((resolve, reject) => {
    signal?.throwIfAborted();
    const cancel = () => {
      clearTimeout(timer);
      reject(signal.reason);
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', cancel);
      resolve();
    }, milliseconds);
    signal?.addEventListener('abort', cancel, { once: true });
  });
}

async function voicePreview(body, signal) {
  const task = await request('/voices/preview', { method: 'POST', body, signal });
  for (let attempt = 0; attempt < 120; attempt += 1) {
    await delay(1500, signal);
    const result = await request(`/voices/preview/${task.id}`, { signal });
    if (result.status === 'ready' && result.url) return result.url;
    if (result.status === 'failed') throw new Error(result.error || 'Tạo giọng nghe thử thất bại.');
  }
  throw new Error('Giọng nghe thử vẫn đang chờ xử lý. Hãy thử lại sau.');
}

export const api = {
  job: (id, signal) => request(`/jobs/${id}`, { signal }),
  action: (id, action, body) => request(`/jobs/${id}/${action}`, { method: 'POST', body }),
  timeline: (id, signal) => request(`/jobs/${id}/timeline`, { signal }),
  updateTimeline: (id, segments, speakers) => request(`/jobs/${id}/timeline`, { method: 'PUT', body: { segments, speakers } }),
  voicePreview,
  auth: (mode, body) => request(`/auth/${mode}`, { method: 'POST', body }),
  logout: () => request('/auth/logout', { method: 'POST' }),
};

export function downloadUrl(src) {
  return `${src}${src.includes('?') ? '&' : '?'}download=1`;
}
