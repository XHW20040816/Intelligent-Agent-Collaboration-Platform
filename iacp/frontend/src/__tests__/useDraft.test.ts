import { act, renderHook } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useDraft } from '../hooks/useDraft';

// hook 内部写入 localStorage 的键带 iacp_draft_ 前缀
const DRAFT_KEY = 'sample';
const STORAGE_KEY = 'iacp_draft_sample';

describe('useDraft 离线草稿', () => {
  beforeEach(() => {
    localStorage.clear();
    vi.useRealTimers();
  });

  it('输入 500ms 后写入 localStorage', async () => {
    vi.useFakeTimers();
    const { result } = renderHook(() => useDraft<string>(DRAFT_KEY, ''));
    act(() => result.current.setValue('帮我写一个登录接口'));
    act(() => {
      vi.advanceTimersByTime(600);
    });
    const raw = localStorage.getItem(STORAGE_KEY);
    expect(raw).toBeTruthy();
    expect(JSON.parse(raw as string).value).toBe('帮我写一个登录接口');
    vi.useRealTimers();
  });

  it('重新挂载时检测到已有草稿但不会自动覆盖当前输入', () => {
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ value: '旧草稿', savedAt: Date.now() }));
    const { result } = renderHook(() => useDraft<string>(DRAFT_KEY, ''));
    expect(result.current.value).toBe('');
    expect(result.current.existing?.value).toBe('旧草稿');
  });

  it('restore 恢复草稿内容，discard 清除存储', () => {
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ value: '待恢复内容', savedAt: Date.now() }));
    const { result } = renderHook(() => useDraft<string>(DRAFT_KEY, ''));
    act(() => result.current.restore());
    expect(result.current.value).toBe('待恢复内容');
    expect(result.current.existing).toBeNull();
    act(() => result.current.discard());
    expect(localStorage.getItem(STORAGE_KEY)).toBeNull();
  });

  it('超过 7 天的旧草稿视为过期并清理', () => {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ value: '过期', savedAt: Date.now() - 8 * 24 * 3600 * 1000 }),
    );
    const { result } = renderHook(() => useDraft<string>(DRAFT_KEY, ''));
    expect(result.current.existing).toBeNull();
    expect(localStorage.getItem(STORAGE_KEY)).toBeNull();
  });
});
