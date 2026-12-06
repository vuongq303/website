import { errorDescription, request, RequestError } from './http.js';

const CHUNK_SIZE = 8 * 1024 * 1024;
const FORMATS = /\.(mp4|mkv|avi|mov|webm)$/i;

function readUpload(key) {
  try { return localStorage.getItem(key); } catch { return null; }
}

function storeUpload(key, id) {
  try {
    if (id) localStorage.setItem(key, id);
    else localStorage.removeItem(key);
  } catch {
    // The current page can still complete the upload.
  }
}

function sendChunk(id, offset, bytes, signal, progress) {
  return new Promise((resolve, reject) => {
    signal.throwIfAborted();
    const xhr = new XMLHttpRequest();
    const abort = () => xhr.abort();
    xhr.open('PUT', `/api/uploads/${id}`);
    xhr.responseType = 'json';
    xhr.setRequestHeader('Upload-Offset', String(offset));
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.upload.onprogress = (event) => progress(offset + event.loaded);
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) resolve(xhr.response);
      else reject(new RequestError(errorDescription(xhr.response?.detail, `Không thể tải phần video (HTTP ${xhr.status}).`), xhr.status));
    };
    xhr.onerror = () => reject(new RequestError('Mất kết nối khi tải video lên.'));
    xhr.onabort = () => reject(new DOMException('Đã dừng tải lên.', 'AbortError'));
    xhr.onloadend = () => signal.removeEventListener('abort', abort);
    signal.addEventListener('abort', abort, { once: true });
    xhr.send(bytes);
  });
}

async function probe(id, signal) {
  const result = await request(`/api/uploads/${id}`, { method: 'HEAD', raw: true, signal });
  return {
    id,
    size: Number(result.headers.get('Upload-Length')),
    offset: Number(result.headers.get('Upload-Offset')),
    chunk_size: Number(result.headers.get('Upload-Chunk-Size')) || CHUNK_SIZE,
  };
}

async function upload(file, user, { signal, progress }) {
  const key = `vietdub-upload:${JSON.stringify([Number(user), file.name, file.size, file.lastModified])}`;
  const previous = readUpload(key);
  let current;
  if (previous && /^[a-f0-9]{32}$/.test(previous)) {
    try {
      const candidate = await probe(previous, signal);
      if (candidate.size === file.size) current = candidate;
    } catch (error) {
      if (![404, 410].includes(error.status)) throw error;
    }
  }
  if (!current) {
    current = await request('/api/uploads', { method: 'POST', body: { filename: file.name, size: file.size }, signal });
    storeUpload(key, current.id);
  }
  const blockSize = Math.min(current.chunk_size || CHUNK_SIZE, CHUNK_SIZE);
  let { offset } = current;
  for (let retries = 0; offset < file.size;) {
    progress(offset);
    const bytes = file.slice(offset, Math.min(file.size, offset + blockSize));
    try {
      const result = await sendChunk(current.id, offset, bytes, signal, progress);
      if (!Number.isSafeInteger(result?.offset) || result.offset <= offset || result.offset > file.size) {
        throw new RequestError('Máy chủ trả về vị trí tải lên không hợp lệ.');
      }
      offset = result.offset;
      retries = 0;
    } catch (error) {
      if (signal.aborted || [401, 403, 413].includes(error.status) || retries >= 2) throw error;
      retries += 1;
      offset = (await probe(current.id, signal)).offset;
    }
  }
  progress(file.size);
  const job = await request(`/api/uploads/${current.id}/complete`, { method: 'POST', signal });
  storeUpload(key, null);
  return job;
}

const root = document.querySelector('[data-upload]');
if (root) {
  const input = root.querySelector('#video-file');
  const zone = root.querySelector('[data-dropzone]');
  const choose = root.querySelector('[data-upload-choose]');
  const resume = root.querySelector('[data-upload-resume]');
  const pause = root.querySelector('[data-upload-pause]');
  const meter = root.querySelector('[data-upload-progress]');
  const title = root.querySelector('[data-upload-title]');
  const note = root.querySelector('[data-upload-note]');
  const notice = root.querySelector('[data-upload-error]');
  let file;
  let operation;

  async function select(next) {
    if (!next || operation) return;
    notice.hidden = true;
    if (!FORMATS.test(next.name) || !next.size) {
      notice.textContent = next.size ? 'Hãy chọn video MP4, MKV, AVI, MOV hoặc WEBM.' : 'Tệp video không có dữ liệu.';
      notice.hidden = false;
      return;
    }
    operation = new AbortController();
    file = next;
    meter.value = 0;
    meter.hidden = false;
    pause.hidden = false;
    resume.hidden = true;
    choose.hidden = true;
    title.textContent = 'Đang tải video lên';
    note.textContent = next.name;
    try {
      const job = await upload(file, root.dataset.userId, {
        signal: operation.signal,
        progress: (bytes) => {
          meter.value = Math.floor(bytes / file.size * 100);
          if (meter.value === 100) title.textContent = 'Đang xác nhận lượt tải';
        },
      });
      location.assign(`/projects/${job.id}`);
    } catch (error) {
      if (error.name !== 'AbortError') {
        notice.textContent = error.message;
        notice.hidden = false;
      }
      title.textContent = 'Lượt tải chưa hoàn tất';
      note.textContent = 'Phần đã nhận được giữ trên máy chủ.';
      pause.hidden = true;
      resume.hidden = false;
      choose.hidden = false;
    } finally {
      operation = null;
    }
  }

  choose.addEventListener('click', () => input.click());
  pause.addEventListener('click', () => operation?.abort());
  resume.addEventListener('click', () => select(file));
  input.addEventListener('change', () => {
    select(input.files[0]);
    input.value = '';
  });
  zone.addEventListener('dragover', (event) => {
    event.preventDefault();
    if (!operation) zone.classList.add('dragged');
  });
  zone.addEventListener('dragleave', (event) => {
    if (!zone.contains(event.relatedTarget)) zone.classList.remove('dragged');
  });
  zone.addEventListener('drop', (event) => {
    event.preventDefault();
    zone.classList.remove('dragged');
    select(event.dataTransfer.files[0]);
  });
  addEventListener('pagehide', () => operation?.abort());
}
