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

  it('草稿 JSON 损坏时静默忽略而不是抛错', () => {
    localStorage.setItem(STORAGE_KEY, '{not-json');
    const { result } = renderHook(() => useDraft<string>(DRAFT_KEY, ''));
    expect(result.current.existing).toBeNull();
    expect(result.current.value).toBe('');
  });

  it('缺少 savedAt 的草稿不被识别为可恢复', () => {
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ value: '没有时间戳' }));
    const { result } = renderHook(() => useDraft<string>(DRAFT_KEY, ''));
    expect(result.current.existing).toBeNull();
  });

  it('存储里是 null 字面量时按无草稿处理', () => {
    localStorage.setItem(STORAGE_KEY, 'null');
    const { result } = renderHook(() => useDraft<string>(DRAFT_KEY, ''));
    expect(result.current.existing).toBeNull();
  });

  it('草稿内容与初始值相同时不提示恢复', () => {
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ value: '一样', savedAt: Date.now() }));
    const { result } = renderHook(() => useDraft<string>(DRAFT_KEY, '一样'));
    expect(result.current.existing).toBeNull();
  });

  it('localStorage 写入失败时静默降级，不影响输入', async () => {
    // 直接替换全局 localStorage：配额不足/隐私模式下 setItem 会抛错，
    // 草稿功能应静默降级而不是把异常抛给页面
    vi.stubGlobal('localStorage', {
      getItem: () => null,
      setItem: () => {
        throw new Error('QuotaExceededError');
      },
      removeItem: () => {},
    } as unknown as Storage);
    const { result } = renderHook(() => useDraft<string>(DRAFT_KEY, ''));

    act(() => result.current.setValue('写不进去也不崩'));
    await new Promise((resolve) => setTimeout(resolve, 700));

    expect(result.current.value).toBe('写不进去也不崩');
    vi.unstubAllGlobals();
  });

  it('没有可恢复草稿时 restore 直接返回', () => {
    const { result } = renderHook(() => useDraft<string>(DRAFT_KEY, '初始值'));
    act(() => result.current.restore());
    expect(result.current.value).toBe('初始值');
    expect(result.current.existing).toBeNull();
  });

  it('clear 清除草稿并复位 dirty 标记', () => {
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ value: '提交前草稿', savedAt: Date.now() }));
    const { result } = renderHook(() => useDraft<string>(DRAFT_KEY, ''));
    expect(result.current.existing?.value).toBe('提交前草稿');

    act(() => result.current.clear());
    expect(localStorage.getItem(STORAGE_KEY)).toBeNull();
    expect(result.current.existing).toBeNull();
  });
});
