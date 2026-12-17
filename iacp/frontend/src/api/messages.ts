import { api } from './client';

/** 会话消息与动态成团群聊。 */

export const messageApi = {
  list: (sessionId?: string, page = 1, pageSize = 50) =>
    api
      .get('/messages', { params: { session_id: sessionId, page, page_size: pageSize } })
      .then((r) => r.data),
  // 动态成团：群列表与单个群的完整群聊记录
  groups: () => api.get('/messages/groups').then((r) => r.data),
  group: (groupId: string) => api.get(`/messages/groups/${groupId}`).then((r) => r.data),
};
