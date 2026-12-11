import { describe, expect, it, beforeEach } from 'vitest';
import { tokenStore } from '../api';

describe('tokenStore（Cookie 认证的登录态契约）', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it('登录后仅持久化用户信息，token 不落 localStorage', () => {
    tokenStore.set('access-abc', 'refresh-def', { id: 'u1', username: 'admin', role: 'admin' });
    expect(tokenStore.getUser()?.username).toBe('admin');
    // token 凭据由 HttpOnly Cookie 承载，浏览器脚本不可读写
    expect(localStorage.getItem('iacp_access_token')).toBeNull();
    expect(localStorage.getItem('iacp_refresh_token')).toBeNull();
  });

  it('clear 只清用户快照，不触碰其他 localStorage 键', () => {
    localStorage.setItem('iacp_device_id', 'dev-1');
    tokenStore.set('a', 'r', { id: 'u1' });
    tokenStore.clear();
    expect(tokenStore.getUser()).toBeNull();
    expect(localStorage.getItem('iacp_device_id')).toBe('dev-1');
  });

  it('set 无用户时不写快照', () => {
    tokenStore.set('a', 'r');
    expect(localStorage.getItem('iacp_user')).toBeNull();
  });

  it('setUser 单独写快照，clear 后清空', () => {
    tokenStore.setUser({ id: 'u2' });
    expect(tokenStore.getUser()).toEqual({ id: 'u2' });
    tokenStore.clear();
    expect(tokenStore.getUser()).toBeNull();
  });

  it('损坏的用户信息不会抛异常', () => {
    localStorage.setItem('iacp_user', '{not-json');
    expect(() => tokenStore.getUser()).not.toThrow();
    expect(tokenStore.getUser()).toBeNull();
  });
});
