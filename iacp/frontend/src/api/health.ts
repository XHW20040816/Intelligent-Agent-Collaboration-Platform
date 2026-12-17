import { api } from './client';

/** 探活与系统健康明细。 */

export const healthApi = {
  // 公开探活：只返回整体状态与图投影三态，供顶栏在线状态轮询
  check: () => api.get('/health').then((r) => r.data),
  // 登录后明细：数据库/Redis/存储/并发闸门/图投影，供系统健康页使用
  details: () => api.get('/system/health').then((r) => r.data),
};
