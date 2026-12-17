import { api } from './client';

import type { Team } from '../types';

/** 团队/部门：知识共享的判定主体。 */

export const teamApi = {
  list: () => api.get('/teams').then((r) => r.data as { items: Team[] }),
  create: (name: string, description = '') =>
    api.post('/teams', { name, description }).then((r) => r.data as Team),
  remove: (id: string) =>
    api
      .delete(`/teams/${id}`)
      .then(
        (r) => r.data as { deleted: string; members_detached: number; articles_demoted: number },
      ),
};
