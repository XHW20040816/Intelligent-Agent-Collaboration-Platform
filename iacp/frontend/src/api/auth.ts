import { api, tokenStore } from './client';

/** 登录 / 注册 / MFA / 恢复码：所有写 Cookie 的入口都在这里。 */

const DEVICE_ID_KEY = 'iacp_device_id';

function getDeviceId(): string {
  const stored = localStorage.getItem(DEVICE_ID_KEY);
  if (stored) return stored;
  const c = globalThis.crypto;
  const generated =
    c && typeof c.randomUUID === 'function'
      ? c.randomUUID()
      : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
  localStorage.setItem(DEVICE_ID_KEY, generated);
  return generated;
}

export const authApi = {
  login: (
    username: string,
    password: string,
    captcha?: { captcha_id: string; captcha_answer: string },
    mfaCode?: string,
  ) =>
    api
      .post(
        '/auth/login',
        {
          username,
          password,
          ...(captcha
            ? { captcha_id: captcha.captcha_id, captcha_answer: captcha.captcha_answer }
            : {}),
          ...(mfaCode ? { mfa_code: mfaCode } : {}),
        },
        { headers: { 'X-Device-Id': getDeviceId() } },
      )
      .then((r) => {
        tokenStore.set(r.data.access_token, r.data.refresh_token, r.data.user);
        return r.data;
      }),
  captcha: () =>
    api
      .get('/auth/captcha')
      .then((r) => r.data as { captcha_id: string; image: string; expires_in: number }),
  mfaStatus: () => api.get('/auth/mfa/status').then((r) => r.data as { enabled: boolean }),
  mfaSetup: () =>
    api
      .post('/auth/mfa/setup')
      .then(
        (r) => r.data as { secret: string; otpauth_uri: string; digits: number; period: number },
      ),
  mfaEnable: (code: string) => api.post('/auth/mfa/enable', { code }).then((r) => r.data),
  mfaDisable: (code: string) => api.post('/auth/mfa/disable', { code }).then((r) => r.data),
  changePassword: (currentPassword: string, newPassword: string) =>
    api
      .post('/auth/change-password', {
        current_password: currentPassword,
        new_password: newPassword,
      })
      .then((r) => r.data),
  // TOTP 恢复码：明文只在生成响应里出现一次，再生成会作废全部旧码
  generateRecoveryCodes: () =>
    api.post('/auth/recovery-codes').then((r) => r.data as { codes: string[]; count: number }),
  recoveryCodesStatus: () =>
    api.get('/auth/recovery-codes/status').then((r) => r.data as { remaining: number }),
  // 验证器丢失时的备用登录：用户名 + 密码 + 一次性恢复码
  recoveryLogin: (username: string, password: string, recoveryCode: string) =>
    api
      .post(
        '/auth/totp/recovery',
        { username, password, recovery_code: recoveryCode },
        { headers: { 'X-Device-Id': getDeviceId() } },
      )
      .then((r) => {
        tokenStore.set(r.data.access_token, r.data.refresh_token, r.data.user);
        return r.data;
      }),
  register: (
    username: string,
    password: string,
    nickname?: string,
    bootstrapToken?: string,
    email?: string,
  ) =>
    api
      .post(
        '/auth/register',
        { username, password, nickname: nickname || username, email: email || '' },
        bootstrapToken ? { headers: { 'X-Bootstrap-Token': bootstrapToken } } : undefined,
      )
      .then((r) => {
        tokenStore.set(r.data.access_token, r.data.refresh_token, r.data.user);
        return r.data;
      }),
  logout: async () => {
    try {
      // refresh_token 由 HttpOnly Cookie 携带，后端同时清除两个 Cookie
      await api.post('/auth/logout', {});
    } finally {
      tokenStore.clear();
    }
  },
};
