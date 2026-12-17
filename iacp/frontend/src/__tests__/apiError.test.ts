import { describe, expect, it } from 'vitest';

import { apiErrorMessage, describeApiError } from '../utils/apiError';

const dict: Record<string, string> = {
  'err.mfa_required': '需要动态验证码',
};
const t = (key: string, fallback?: string) => dict[key] ?? fallback ?? key;

function httpError(status: number, detail: unknown): unknown {
  return { response: { status, data: { detail } }, message: 'Request failed' };
}

describe('describeApiError', () => {
  it('字符串 detail 原样返回', () => {
    expect(describeApiError(httpError(404, '项目不存在'))).toEqual({
      text: '项目不存在',
      code: '',
      status: 404,
    });
  });

  it('{ code, message } 优先用 i18n 词条', () => {
    const err = httpError(401, { code: 'mfa_required', message: 'MFA required' });
    expect(describeApiError(err, t).text).toBe('需要动态验证码');
    expect(describeApiError(err, t).code).toBe('mfa_required');
  });

  it('未知业务码回退到后端 message，不再渲染 object', () => {
    const err = httpError(400, { code: 'brand_new_code', message: '新业务错误' });
    expect(describeApiError(err, t).text).toBe('新业务错误');
  });

  it('无 detail 时退回 axios message', () => {
    expect(describeApiError(new Error('timeout of 5000ms exceeded')).text).toBe(
      'timeout of 5000ms exceeded',
    );
  });

  it('什么都不认识时返回空串，由调用方给兜底文案', () => {
    expect(apiErrorMessage({}, undefined, '请求失败')).toBe('请求失败');
  });
});
