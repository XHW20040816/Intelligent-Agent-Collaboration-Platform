import { api, LONG_RUNNING_TIMEOUT } from './client';

/** Pro 扩展能力：多轮方案草拟与文档生成（结果不落任务）。 */

export const proApi = {
  draftPlan: (topic: string, context = '', maxRounds = 3) =>
    api
      .post(
        '/pro/plans/draft',
        { topic, context, max_rounds: maxRounds },
        { timeout: LONG_RUNNING_TIMEOUT },
      )
      .then((r) => r.data as Record<string, unknown>),
  generateDocument: (description: string, context = '', filename?: string) =>
    api
      .post(
        '/pro/documents/generate',
        { description, context, ...(filename ? { filename } : {}) },
        { timeout: LONG_RUNNING_TIMEOUT },
      )
      .then((r) => r.data as Record<string, unknown>),
};
