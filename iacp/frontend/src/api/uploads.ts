import { api } from './client';

/**
 * 大文件分片上传（断点续传）：单片 sha256 + 整文件 sha256，
 * 会话记录落 localStorage，7 天内可续传。
 */

const UPLOAD_SESSIONS_KEY = 'iacp_chunk_upload_sessions';
/** 单片 8MB：与后端单片上限一致，尽量减少请求次数 */
export const UPLOAD_CHUNK_SIZE = 8 * 1024 * 1024;
/** 超过该大小的单文件走分片通道（普通 FormData 通道受单请求上限约束） */
export const CHUNKED_UPLOAD_THRESHOLD = 20 * 1024 * 1024;

interface StoredUploadSession {
  id: string;
  fingerprint: string;
  filename: string;
  totalSize: number;
  chunkSize: number;
  savedAt: number;
}

function loadStoredSessions(): Record<string, StoredUploadSession> {
  try {
    return JSON.parse(localStorage.getItem(UPLOAD_SESSIONS_KEY) || '{}');
  } catch {
    return {};
  }
}

function persistSession(s: StoredUploadSession) {
  const all = loadStoredSessions();
  // 只保留 7 天内的会话记录，防止 localStorage 无限膨胀
  const cutoff = Date.now() - 7 * 24 * 3600 * 1000;
  for (const key of Object.keys(all)) {
    if (all[key].savedAt < cutoff) delete all[key];
  }
  all[s.fingerprint] = s;
  localStorage.setItem(UPLOAD_SESSIONS_KEY, JSON.stringify(all));
}

function dropSession(fingerprint: string) {
  const all = loadStoredSessions();
  delete all[fingerprint];
  localStorage.setItem(UPLOAD_SESSIONS_KEY, JSON.stringify(all));
}

/** 服务端会话被放弃后，把本地同 sessionId 的断点记录一并清掉，避免下次误续传 */
function dropSessionById(sessionId: string) {
  const all = loadStoredSessions();
  let changed = false;
  for (const key of Object.keys(all)) {
    if (all[key].id === sessionId) {
      delete all[key];
      changed = true;
    }
  }
  if (changed) localStorage.setItem(UPLOAD_SESSIONS_KEY, JSON.stringify(all));
}

async function sha256Hex(buf: ArrayBuffer): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', buf);
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
}

export const uploadApi = {
  status: (sessionId: string) => api.get(`/uploads/${sessionId}`).then((r) => r.data),
  // 放弃上传：删除服务端会话与临时分片，并清掉本地断点记录
  abort: async (sessionId: string) => {
    const result = await api.post(`/uploads/${sessionId}/abort`);
    dropSessionById(sessionId);
    return result.data;
  },

  /**
   * 单文件分片上传，支持断点续传：
   * 同一文件（名字+大小+修改时间一致）中断后重新上传时，先查服务端会话，
   * 跳过已收分片只补缺片；完成后清除本地记录。
   */
  chunkedUpload: async (
    file: File,
    opts: {
      onProgress?: (received: number, total: number) => void;
      signal?: AbortSignal;
      /** 会话建立后回调，调用方可用于「放弃并清理」时服务端 abort */
      onSession?: (sessionId: string) => void;
    } = {},
  ): Promise<{
    session?: { id: string; filename: string; status: string; project_id?: string };
    project_id: string;
    resumed: boolean;
    received_before: number;
  }> => {
    const fingerprint = `${file.name}:${file.size}:${file.lastModified}`;
    const totalChunks = Math.ceil(file.size / UPLOAD_CHUNK_SIZE);

    let sessionId = '';
    let received = new Set<number>();
    let resumed = false;
    const stored = loadStoredSessions()[fingerprint];
    if (stored && stored.totalSize === file.size) {
      try {
        const st = await uploadApi.status(stored.id);
        if (st.status === 'uploading' && st.total_size === file.size) {
          sessionId = st.id;
          received = new Set<number>(st.received_chunks || []);
          resumed = received.size > 0;
        }
      } catch {
        // 会话已失效（过期/服务端清理），重新走 init
      }
    }

    if (!sessionId) {
      // 整文件 sha256：init 时声明，服务端 complete 阶段强校验拼装结果，
      // 防止"每片都对但拼错了顺序/丢了片"的整文件级损坏
      const whole = await file.arrayBuffer();
      const fileSha256 = await sha256Hex(whole);
      const init = await api
        .post('/uploads/init', {
          filename: file.name,
          total_size: file.size,
          total_chunks: totalChunks,
          chunk_size: UPLOAD_CHUNK_SIZE,
          sha256: fileSha256,
        })
        .then((r) => r.data);
      sessionId = init.id;
      received = new Set<number>(init.received_chunks || []);
    }
    opts.onSession?.(sessionId);
    const receivedBefore = received.size;
    persistSession({
      id: sessionId,
      fingerprint,
      filename: file.name,
      totalSize: file.size,
      chunkSize: UPLOAD_CHUNK_SIZE,
      savedAt: Date.now(),
    });

    for (let index = 0; index < totalChunks; index++) {
      if (received.has(index)) {
        opts.onProgress?.(received.size, totalChunks);
        continue;
      }
      if (opts.signal?.aborted) throw new DOMException('上传已中止', 'AbortError');
      const start = index * UPLOAD_CHUNK_SIZE;
      const buf = await file
        .slice(start, Math.min(start + UPLOAD_CHUNK_SIZE, file.size))
        .arrayBuffer();
      // 单片 sha256：服务端带 X-Chunk-Sha256 时强校验，弱网下能发现坏片
      const digest = await sha256Hex(buf);
      await api.put(`/uploads/${sessionId}/chunks/${index}`, buf, {
        headers: { 'Content-Type': 'application/octet-stream', 'X-Chunk-Sha256': digest },
        signal: opts.signal,
      });
      received.add(index);
      opts.onProgress?.(received.size, totalChunks);
    }

    const done = await api
      .post(`/uploads/${sessionId}/complete`, {}, { signal: opts.signal })
      .then((r) => r.data);
    dropSession(fingerprint);
    return { ...done, resumed, received_before: receivedBefore };
  },
};
