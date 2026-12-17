import { api, LONG_RUNNING_TIMEOUT } from './client';

import type { AuditChainVerifyResult, AuditLogPage } from '../types';

/** 审计日志：查询、哈希链校验与按保留期截断。 */

// 需要 audit:read 权限（管理员/运维）；普通用户调用会 403，页面按无权限展示。
export const auditApi = {
  list: (
    params: {
      page?: number;
      page_size?: number;
      action?: string;
      target_type?: string;
      actor_id?: string;
    } = {},
  ) => api.get('/audit-logs', { params }).then((r) => r.data as AuditLogPage),
  // 全链重放可能扫上万行，别用默认超时
  verifyChain: (limit = 1000) =>
    api
      .get('/audit-logs/chain/verify', { params: { limit }, timeout: LONG_RUNNING_TIMEOUT })
      .then((r) => r.data as AuditChainVerifyResult),
  // 按保留期截断审计链：不可逆，后端要求独立的 audit:purge 权限
  purge: (days: number) =>
    api
      .post('/audit-logs/purge', null, { params: { days } })
      .then((r) => r.data as { deleted: number; anchor?: string }),
};
