/**
 * API 层统一出口。
 *
 * 之前是单文件 `src/api.ts`（990 行），按业务域拆到 `src/api/*` 之后，
 * 这个 index 只做 re-export：调用方仍然 `import { projectApi } from '../api'`，
 * 一行都不用改。新增接口请放到对应域文件里，别再往这里堆实现。
 */
export { api, fetchAllPages, LONG_RUNNING_TIMEOUT, tokenStore } from './client';

export { agentApi } from './agents';
export { auditApi } from './audit';
export { authApi } from './auth';
export { configApi, executionApi, taskApi } from './tasks';
export { createStatusWebSocket } from './ws';
export { healthApi } from './health';
export { intentApi } from './intents';
export { knowledgeApi } from './knowledge';
export { messageApi } from './messages';
export { encodeFilePath, projectApi } from './projects';
export { proApi } from './pro';
export { skillApi } from './skills';
export { teamApi } from './teams';
export { CHUNKED_UPLOAD_THRESHOLD, uploadApi, UPLOAD_CHUNK_SIZE } from './uploads';
export { userApi } from './users';
export type { PlatformUser, UserPage } from './users';
export { permissionAdminApi } from './permissions';
export type { PathRuleItem, PermissionPoint } from './permissions';
export { conflictApi, opsApi, storageAdminApi } from './admin';
export type { OpsMetrics, RaceConflictItem, StorageTrashItem } from './admin';
