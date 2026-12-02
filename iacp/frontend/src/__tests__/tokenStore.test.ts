import { describe, expect, it, beforeEach } from 'vitest';
import { tokenStore } from '../api';

describe('tokenStore（登录态的本地存储契约）', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it('登录后能读到 access / refresh / user 三项', () => {
    tokenStore.set('access-abc', 'refresh-def', { id: 'u1', username: 'admin', role: 'admin' });
    expect(tokenStore.getAccess()).toBe('access-abc');
    expect(tokenStore.getRefresh()).toBe('refresh-def');
    expect(localStorage.getItem('iacp_access_token')).toBe('access-abc');
    expect(localStorage.getItem('iacp_refresh_token')).toBe('refresh-def');
  });

  it('refresh 为空时不会覆盖已存的 refresh_token', () => {
    tokenStore.set('a1', 'r1');
    tokenStore.set('a2', null);
    expect(tokenStore.getAccess()).toBe('a2');
    expect(tokenStore.getRefresh()).toBe('r1');
  });

  it('clear 会同时清掉三个键，避免残留登录态', () => {
    tokenStore.set('a', 'r', { id: 'u1' });
    tokenStore.clear();
    expect(tokenStore.getAccess()).toBeNull();
    expect(tokenStore.getRefresh()).toBeNull();
    expect(tokenStore.getUser()).toBeNull();
  });

  it('损坏的用户信息不会抛异常', () => {
    localStorage.setItem('iacp_user', '{not-json');
    expect(() => tokenStore.getUser()).not.toThrow();
    expect(tokenStore.getUser()).toBeNull();
  });
});
