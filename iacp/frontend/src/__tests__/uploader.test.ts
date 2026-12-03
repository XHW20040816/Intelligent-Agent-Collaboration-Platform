import { describe, expect, it, beforeEach, vi } from 'vitest';
import { webcrypto } from 'node:crypto';
import { uploadApi, CHUNKED_UPLOAD_THRESHOLD } from '../api';

// jsdom 的 crypto 没有 subtle，用 Node webcrypto 提供真实的 SHA-256
vi.stubGlobal('crypto', webcrypto);

// mock axios：api.ts 模块加载时调用 axios.create 拿到实例。
// vi.mock 会被提升到顶部，因此用 vi.hoisted 提前创建共享的实例桩。
const { httpInstance } = vi.hoisted(() => ({
  httpInstance: {
    get: vi.fn(),
    post: vi.fn(),
    put: vi.fn(),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  },
}));
vi.mock('axios', () => ({
  default: {
    create: vi.fn(() => httpInstance),
    post: vi.fn(),
    get: vi.fn(),
    isCancel: vi.fn(() => false),
  },
}));

const MB = 1024 * 1024;

function makeFile(sizeMb: number, name = 'big-app.zip'): File {
  const bytes = new Uint8Array(sizeMb * MB);
  bytes[0] = 0x50; // 让每片内容非全零，哈希才有区分度
  return new File([bytes], name, { type: 'application/zip', lastModified: 1700000000000 });
}

function mockBackend(sessionId = 'sess-1') {
  httpInstance.post.mockImplementation((url: string) => {
    if (url === '/uploads/init') {
      return Promise.resolve({
        data: {
          id: sessionId,
          received_chunks: [],
          total_chunks: 3,
          chunk_size: 8 * MB,
          status: 'uploading',
        },
      });
    }
    if (url.endsWith('/complete')) {
      return Promise.resolve({
        data: { session: { id: sessionId, status: 'completed' }, project_id: 'proj-9' },
      });
    }
    return Promise.resolve({ data: {} });
  });
  httpInstance.put.mockResolvedValue({ data: { index: 0 } });
}

async function digestHex(buf: ArrayBuffer): Promise<string> {
  const d = await webcrypto.subtle.digest('SHA-256', buf);
  return Array.from(new Uint8Array(d))
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
}

describe('uploadApi.chunkedUpload（大文件分片上传）', () => {
  beforeEach(() => {
    localStorage.clear();
    httpInstance.get.mockReset();
    httpInstance.post.mockReset();
    httpInstance.put.mockReset();
  });

  it('超过阈值的大文件按 8MB 分片逐片上传并完成建项目', async () => {
    expect(CHUNKED_UPLOAD_THRESHOLD).toBe(20 * MB);
    const file = makeFile(20); // 20MB -> ceil(20/8) = 3 片
    mockBackend();
    const progress: Array<[number, number]> = [];
    const result = await uploadApi.chunkedUpload(file, {
      onProgress: (r, t) => progress.push([r, t]),
    });

    expect(httpInstance.post).toHaveBeenCalledWith(
      '/uploads/init',
      expect.objectContaining({
        filename: 'big-app.zip',
        total_size: 20 * MB,
        total_chunks: 3,
        chunk_size: 8 * MB,
      }),
    );
    // init 必须声明整文件 sha256，服务端 complete 阶段据此强校验拼装结果
    const initPayload = httpInstance.post.mock.calls.find((c) => c[0] === '/uploads/init')?.[1] as {
      sha256?: string;
    };
    expect(initPayload.sha256).toBe(await digestHex(await file.arrayBuffer()));
    expect(httpInstance.put).toHaveBeenCalledTimes(3);
    expect(httpInstance.post).toHaveBeenCalledWith(
      '/uploads/sess-1/complete',
      {},
      expect.anything(),
    );
    expect(result.project_id).toBe('proj-9');
    expect(result.resumed).toBe(false);
    expect(progress.at(-1)).toEqual([3, 3]);
    // 上传成功后本地断点记录应被清除
    expect(localStorage.getItem('iacp_chunk_upload_sessions') || '{}').not.toContain('sess-1');
  });

  it('单片携带 sha256 头且与内容一致（弱网坏片可被发现）', async () => {
    const file = makeFile(20);
    mockBackend();
    await uploadApi.chunkedUpload(file);

    const firstCall = httpInstance.put.mock.calls[0];
    const [url, body, config] = firstCall;
    expect(url).toBe('/uploads/sess-1/chunks/0');
    expect(body).toBeInstanceOf(ArrayBuffer);
    expect((body as ArrayBuffer).byteLength).toBe(8 * MB);
    const expected = await webcrypto.subtle.digest('SHA-256', body as ArrayBuffer);
    const expectedHex = Array.from(new Uint8Array(expected))
      .map((b) => b.toString(16).padStart(2, '0'))
      .join('');
    expect(config.headers['X-Chunk-Sha256']).toBe(expectedHex);
    expect(config.headers['Content-Type']).toBe('application/octet-stream');
  });

  it('断点续传：服务端已收的分片被跳过，只补缺片', async () => {
    const file = makeFile(20);
    // 先留一条本地会话记录（fingerprint = 名字:大小:修改时间）
    localStorage.setItem(
      'iacp_chunk_upload_sessions',
      JSON.stringify({
        [`${file.name}:${file.size}:${file.lastModified}`]: {
          id: 'sess-keep',
          fingerprint: `${file.name}:${file.size}:${file.lastModified}`,
          filename: file.name,
          totalSize: file.size,
          chunkSize: 8 * MB,
          savedAt: Date.now(),
        },
      }),
    );
    httpInstance.get.mockResolvedValue({
      data: {
        id: 'sess-keep',
        status: 'uploading',
        total_size: file.size,
        chunk_size: 8 * MB,
        received_chunks: [0],
      },
    });
    mockBackend('sess-keep');

    const result = await uploadApi.chunkedUpload(file);
    expect(result.resumed).toBe(true);
    expect(result.received_before).toBe(1);
    // 不应再调用 init（复用已有会话），只补第 1、2 片
    expect(httpInstance.post).not.toHaveBeenCalledWith('/uploads/init', expect.anything());
    expect(httpInstance.put).toHaveBeenCalledTimes(2);
    expect(httpInstance.put).toHaveBeenCalledWith(
      '/uploads/sess-keep/chunks/1',
      expect.anything(),
      expect.anything(),
    );
    expect(httpInstance.put).toHaveBeenCalledWith(
      '/uploads/sess-keep/chunks/2',
      expect.anything(),
      expect.anything(),
    );
    expect(httpInstance.post).toHaveBeenCalledWith(
      '/uploads/sess-keep/complete',
      {},
      expect.anything(),
    );
  });

  it('本地记录的会话在服务端已失效时重新走 init', async () => {
    const file = makeFile(20);
    localStorage.setItem(
      'iacp_chunk_upload_sessions',
      JSON.stringify({
        [`${file.name}:${file.size}:${file.lastModified}`]: {
          id: 'sess-dead',
          fingerprint: `${file.name}:${file.size}:${file.lastModified}`,
          filename: file.name,
          totalSize: file.size,
          chunkSize: 8 * MB,
          savedAt: Date.now(),
        },
      }),
    );
    httpInstance.get.mockRejectedValue(new Error('404'));
    mockBackend('sess-new');

    const result = await uploadApi.chunkedUpload(file);
    expect(httpInstance.post).toHaveBeenCalledWith(
      '/uploads/init',
      expect.objectContaining({ filename: 'big-app.zip' }),
    );
    expect(result.resumed).toBe(false);
    expect(httpInstance.put).toHaveBeenCalledTimes(3);
  });

  it('signal 已中止时不再上传分片，本地断点记录保留供续传', async () => {
    const file = makeFile(20);
    mockBackend();
    const controller = new AbortController();
    controller.abort();

    await expect(
      uploadApi.chunkedUpload(file, { signal: controller.signal }),
    ).rejects.toMatchObject({ name: 'AbortError' });
    // init 可能已建立会话，但分片必须一个都没发
    expect(httpInstance.put).not.toHaveBeenCalled();
    // 本地断点记录保留：重新选择同一文件可续传
    expect(localStorage.getItem('iacp_chunk_upload_sessions')).toContain(file.name);
  });
});
