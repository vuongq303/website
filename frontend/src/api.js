async function errorMessage(response) {
  const data = await response.json().catch(() => ({}));
  const detail = data.detail ?? data.message;
  if (Array.isArray(detail)) {
    return detail.map((error) => error.msg).join(' · ') || 'Dữ liệu không hợp lệ.';
  }
  return detail || `Yêu cầu thất bại (HTTP ${response.status}).`;
}

async function request(path, { method = 'GET', body, blob = false, signal } = {}) {
  let response;
  try {
    response = await fetch(`/api${path}`, {
      method, signal,
      headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (error) {
    if (error.name === 'AbortError') throw error;
    throw new Error('Không kết nối được với máy chủ VietDub.');
  }
  if (!response.ok) throw new Error(await errorMessage(response));
  return blob ? response.blob() : response.json();
}

export function upload(file, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', `/api/upload?filename=${encodeURIComponent(file.name)}`);
    xhr.responseType = 'json';
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable) onProgress(Math.floor(event.loaded / event.total * 100));
    };
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) resolve(xhr.response);
      else reject(new Error(xhr.response?.detail || `Không thể tải video lên (HTTP ${xhr.status}).`));
    };
    xhr.onerror = () => reject(new Error('Mất kết nối khi tải video lên.'));
    xhr.send(file);
  });
}

export const api = {
  health: (signal) => request('/health', { signal }),
  voices: (signal) => request('/voices', { signal }),
  jobs: (signal) => request('/jobs', { signal }),
  job: (id, signal) => request(`/jobs/${id}`, { signal }),
  action: (id, action, body) => request(`/jobs/${id}/${action}`, { method: 'POST', body }),
  timeline: (id, signal) => request(`/jobs/${id}/timeline`, { signal }),
  updateTimeline: (id, segments, speakers) => request(`/jobs/${id}/timeline`, { method: 'PUT', body: { segments, speakers } }),
  voicePreview: (body) => request('/voices/preview', { method: 'POST', body, blob: true }),
};

export function downloadUrl(src) {
  return `${src}${src.includes('?') ? '&' : '?'}download=1`;
}
