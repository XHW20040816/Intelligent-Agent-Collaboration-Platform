import { api } from './client';

/** 运维侧只读/维护接口：存储回收站、竞速冲突裁决、运行指标（均需管理员权限）。 */

// ─── 存储运维（管理员，config:manage） ───────────────────────────────

export interface StorageTrashItem {
  key: string;
  trash_key?: string;
  size?: number;
  /** 本地后端为 epoch 秒，OSS 后端可能为 null */
  deleted_at?: number | string | null;
  purge_at?: number | string | null;
}

export const storageAdminApi = {
  trash: () => api.get('/admin/storage/trash').then((r) => r.data as { items: StorageTrashItem[] }),
  // 把指定对象移入回收站（软删除）
  trashObject: (key: string) =>
    api
      .post('/admin/storage/trash', { key })
      .then((r) => r.data as { key: string; trash_key: string; purge_at: number }),
  restore: (key: string) =>
    api
      .post('/admin/storage/restore', { key })
      .then((r) => r.data as { key: string; restored: boolean }),
  // 物理删除超过保留期的对象：不可逆
  purge: () => api.post('/admin/storage/purge').then((r) => r.data as { purged: string[] }),
  lifecycle: (days: number) =>
    api
      .post('/admin/storage/lifecycle', { days })
      .then((r) => r.data as { ok?: boolean; rule?: string; detail?: string }),
  health: () =>
    api.get('/admin/storage/health').then(
      (r) =>
        r.data as {
          backend?: string;
          bucket?: string;
          writable?: boolean;
          ok?: boolean;
          detail?: string;
        },
    ),
};

// ─── 竞速冲突裁决（管理员，agent:manage） ────────────────────────────

export interface RaceConflictItem {
  id: string;
  task_id: string;
  subtask_id?: string | null;
  agent_type?: string | null;
  path: string;
  winner_agent_id?: string | null;
  other_agent_id?: string | null;
  resolution?: string | null;
  status: string;
  detail?: unknown;
}

export const conflictApi = {
  list: (status = 'pending', page = 1, pageSize = 20) =>
    api
      .get('/admin/race-conflicts', { params: { status, page, page_size: pageSize } })
      .then((r) => r.data as { items: RaceConflictItem[]; total?: number }),
  resolve: (id: string, resolution: 'winner' | 'loser' | 'manual') =>
    api
      .post(`/admin/race-conflicts/${id}/resolve`, { resolution })
      .then((r) => r.data as { id: string; resolution: string; status: string }),
};

// ─── 运行指标（管理员） ──────────────────────────────────────────────

export interface OpsMetrics {
  generated_at?: string;
  tasks_by_profile: Record<
    string,
    { total: number; by_status: Record<string, number>; success_rate: number }
  >;
  outbox: {
    by_status: Record<string, number>;
    publish_latency: { samples: number; avg_seconds: number | null; max_seconds: number | null };
  };
  idempotency_records: number;
  cross_profile_violations: number;
  neo4j_sync: { at: string; lag_seconds: number } | null;
  swallowed_exceptions: Record<string, number>;
}

export const opsApi = {
  metrics: () => api.get('/ops/metrics').then((r) => r.data as OpsMetrics),
};
