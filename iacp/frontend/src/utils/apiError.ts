/**
 * 接口错误的统一解读。
 *
 * 后端错误有两种形态：
 * - `detail: "项目不存在"`：普通字符串；
 * - `detail: { code, message }`：需要前端分支处理的业务码（如登录时的
 *   `mfa_required`）。
 * 页面里常见的 `detail || fallback` 一旦遇到第二种就会把对象渲染成
 * "[object Object]"。这里统一收敛成一句可读文案，并优先用 i18n 词条
 * 翻译 `detail.code`，让中英文界面都能给出同一条提示。
 */

export interface ApiErrorDetail {
  code?: string;
  message?: string;
  [key: string]: unknown;
}

export interface DescribedApiError {
  /** 可直接展示的文案 */
  text: string;
  /** 后端业务码（无则空串） */
  code: string;
  /** HTTP 状态码（无则 0） */
  status: number;
}

type Translator = (key: string, fallback?: string) => string;

function pickDetail(err: unknown): unknown {
  const anyErr = err as { response?: { data?: { detail?: unknown } } } | null;
  return anyErr?.response?.data?.detail;
}

function pickStatus(err: unknown): number {
  const anyErr = err as { response?: { status?: number } } | null;
  return typeof anyErr?.response?.status === 'number' ? anyErr.response.status : 0;
}

/** 把任意抛出物解析为 { text, code, status }。 */
export function describeApiError(err: unknown, t?: Translator): DescribedApiError {
  const detail = pickDetail(err);
  const status = pickStatus(err);

  if (detail && typeof detail === 'object') {
    const obj = detail as ApiErrorDetail;
    const code = typeof obj.code === 'string' ? obj.code : '';
    const raw = typeof obj.message === 'string' ? obj.message : '';
    if (code && t) {
      const translated = t(`err.${code}`, raw || code);
      if (translated) return { text: translated, code, status };
    }
    if (raw) return { text: raw, code, status };
    if (code) return { text: code, code, status };
  }

  if (typeof detail === 'string' && detail.trim()) {
    return { text: detail, code: '', status };
  }

  const message = (err as { message?: unknown } | null)?.message;
  if (typeof message === 'string' && message.trim()) {
    return { text: message, code: '', status };
  }
  return { text: '', code: '', status };
}

/** 只取文案的便捷版本，供页面兜底提示使用。 */
export function apiErrorMessage(err: unknown, t?: Translator, fallback = ''): string {
  return describeApiError(err, t).text || fallback;
}
