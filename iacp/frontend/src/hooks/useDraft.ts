import { useEffect, useRef, useState } from 'react';

interface StoredDraft<T> {
  value: T;
  savedAt: number;
}

const PREFIX = 'iacp_draft_';
const MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000;

function readDraft<T>(key: string): StoredDraft<T> | null {
  try {
    const raw = localStorage.getItem(PREFIX + key);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as StoredDraft<T>;
    if (!parsed || typeof parsed.savedAt !== 'number') return null;
    if (Date.now() - parsed.savedAt > MAX_AGE_MS) {
      localStorage.removeItem(PREFIX + key);
      return null;
    }
    return parsed;
  } catch {
    return null;
  }
}

export interface DraftState<T> {
  value: T;
  setValue: (next: T | ((prev: T) => T)) => void;
  /** 检测到的上一份草稿（用于展示“恢复/丢弃”提示） */
  existing: StoredDraft<T> | null;
  restore: () => void;
  discard: () => void;
  /** 提交成功后清除草稿 */
  clear: () => void;
}

/**
 * 意图/表单的离线草稿：输入停顿 500ms 落 localStorage，刷新或断网回来可恢复。
 * 只有用户真实输入过（dirty）才会写盘，避免挂载时把空值当成草稿。
 */
export function useDraft<T>(key: string, initial: T): DraftState<T> {
  const [value, setValueState] = useState<T>(initial);
  const [existing, setExisting] = useState<StoredDraft<T> | null>(null);
  const dirty = useRef(false);
  const skipNextPersist = useRef(false);

  useEffect(() => {
    const stored = readDraft<T>(key);
    if (stored && stored.value !== initial) {
      setExisting(stored);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);

  useEffect(() => {
    if (!dirty.current || skipNextPersist.current) {
      skipNextPersist.current = false;
      return;
    }
    const timer = window.setTimeout(() => {
      try {
        localStorage.setItem(PREFIX + key, JSON.stringify({ value, savedAt: Date.now() }));
      } catch {
        // 配额不足或隐私模式：静默降级，草稿功能不影响主流程
      }
    }, 500);
    return () => window.clearTimeout(timer);
  }, [key, value]);

  const setValue = (next: T | ((prev: T) => T)) => {
    dirty.current = true;
    setValueState(next as T);
  };

  const restore = () => {
    if (!existing) return;
    skipNextPersist.current = true;
    dirty.current = true;
    setValueState(existing.value);
    setExisting(null);
  };

  const discard = () => {
    localStorage.removeItem(PREFIX + key);
    setExisting(null);
  };

  const clear = () => {
    dirty.current = false;
    localStorage.removeItem(PREFIX + key);
    setExisting(null);
  };

  return { value, setValue, existing, restore, discard, clear };
}
