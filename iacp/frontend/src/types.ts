export interface AgentCapability {
  name: string;
  description: string;
  language?: string;
  framework?: string;
  tags: string[];
  input_schema: Record<string, string>;
  output_schema: Record<string, string>;
}

export interface Agent {
  id: string;
  name: string;
  type: string;
  model: string;
  api_format: string;
  base_url?: string;
  api_key_masked: string;
  capabilities: AgentCapability[];
  description: string;
  status: 'online' | 'offline' | 'busy' | 'error';
  endpoint: string;
  registered_at: string;
  last_heartbeat?: string;
}

/** 托管进程运行态（GET /agents/{id}/runtime） */
export interface AgentRuntimeInfo {
  running: boolean;
  /** 后端是否支持进程托管；不支持时 reason 给出原因 */
  supported?: boolean;
  reason?: string;
  pid?: number;
  endpoint?: string;
  started_at?: string;
  exit_code?: number | null;
}

/** 审计哈希链校验结论（GET /audit-logs/chain/verify） */
export interface AuditChainVerifyResult {
  valid: boolean;
  checked: number;
  /** 断裂位置（日志 id），无断裂为空串 */
  broken_at: string;
  reason: string;
  /** 主链之外的历史盖章行数量（purge 边界前的存量段） */
  orphans?: number;
}

export interface AuditLogItem {
  id: string;
  actor_id: string;
  actor_name: string;
  actor_role: string;
  action: string;
  target_type: string;
  target_id: string;
  detail: Record<string, unknown> | string | null;
  status_code?: number;
  ip?: string;
  created_at: string;
}

export interface AuditLogPage {
  total: number;
  page: number;
  page_size: number;
  items: AuditLogItem[];
}

export interface SemanticContext {
  domain: string;
  terms: Record<string, string>;
  constraints: string[];
  confidence: number;
}

export interface Intent {
  id: string;
  user_input: string;
  /** 需求里显式写的 @技能名（后端按语法提取，用于展示本次调用了哪些技能） */
  skill_triggers?: string[];
  parsed?: {
    intent_type: string;
    target_description: string;
    requirements: string[];
    constraints: { language: string; framework: string };
    subtasks: SubtaskDef[];
    confidence: number;
    semantic_context?: SemanticContext;
  };
  semantic_context?: SemanticContext;
  project_id?: string;
  status: string;
  created_at: string;
}

export interface SubtaskDef {
  node_id: string;
  agent_type: string;
  description: string;
  dependencies: string[];
}

export interface SubTask {
  id: string;
  task_id: string;
  agent_id?: string;
  description: string;
  status: string;
  dependencies: string[];
  input: Record<string, unknown>;
  output?: Record<string, unknown>;
  started_at?: string;
  completed_at?: string;
  error_message?: string;
}

export interface TaskDAG {
  nodes: {
    node_id: string;
    agent_type: string;
    description: string;
    dependencies: string[];
    files?: string[];
  }[];
  edges: { source: string; target: string; data_type: string }[];
  project?: {
    language?: string;
    framework?: string;
    entry_points?: string[];
    file_tree?: string[];
  };
}

export interface Task {
  id: string;
  intent_id: string;
  dag: TaskDAG;
  subtasks: SubTask[];
  status: string;
  created_at: string;
  runtime_profile?: 'flash' | 'pro';
  engine_version?: string;
  execution_id?: string;
  state_version?: number;
}

export interface KnowledgeStats {
  total_documents: number;
  collection_name: string;
  persist_dir: string;
}

/** 知识条目可见性：私有 / 项目 / 团队 / 公开（默认私有，需所有者显式开放） */
export type KnowledgeVisibility = 'private' | 'project' | 'team' | 'public';

export interface KnowledgeArticle {
  id: string;
  title: string;
  summary: string;
  content: string;
  tags: string[];
  domain: string;
  evidence_ids: string[];
  concept_ids: string[];
  source_count: number;
  visibility: KnowledgeVisibility;
  project_id?: string | null;
  team_id?: string | null;
  /** 服务端算好的可管理标记：只有条目所有者与管理员为 true */
  can_manage?: boolean;
  created_at: string;
  updated_at: string;
}

export type KnowledgeIssueType =
  'empty_content' | 'too_short' | 'duplicate' | 'suspicious_instruction' | 'possible_secret';

export interface KnowledgeQualityReport {
  /** 可见范围内条目总数 */
  total: number;
  /** 本次实际扫描条数 */
  scanned: number;
  /** 单次扫描上限 */
  scan_limit: number;
  /** 命中任一问题的条目数（扫描窗口内） */
  flagged: number;
  issue_counts: Record<KnowledgeIssueType, number>;
  duplicates: { content_hash: string; count: number; article_ids: string[] }[];
  samples: { id: string; title: string; issues: KnowledgeIssueType[] }[];
  generated_at: string;
}

export interface Team {
  id: string;
  name: string;
  description: string;
  member_count: number;
  created_at?: string;
}

export interface OntologyConcept {
  id: string;
  name: string;
  definition: string;
  synonyms: string[];
  domain: string;
  parent_id?: string | null;
  relations: Record<string, string[]>;
}

export interface KnowledgeEvidence {
  document: string;
  metadata: Record<string, string>;
  score: number;
}

export interface KnowledgeQueryResult {
  query: string;
  concepts: { id: string; name: string; definition: string; domain: string }[];
  articles: KnowledgeArticle[];
  evidence: KnowledgeEvidence[];
}

/** Neo4j 图节点：labels 与属性由后端原样透传（属性值可能是数字/数组） */
export interface GraphNode {
  labels: string[];
  properties: Record<string, unknown>;
}

/** 两个概念之间的关联路径（GET /knowledge/graph/related） */
export interface GraphRelatedResult {
  enabled: boolean;
  paths: { nodes: GraphNode[]; length: number }[];
  error?: string;
}

/** 文件影响面（GET /knowledge/graph/files/impact） */
export interface GraphFileImpactItem {
  task_id: string;
  task_status: string;
  subtask_id: string;
  node_id: string;
  agent_type: string;
}

export interface GraphFileImpactResult {
  enabled: boolean;
  tasks: GraphFileImpactItem[];
  error?: string;
}

/** 概念多跳追溯（GET /knowledge/graph/concepts/{id}） */
export interface GraphTraceResult {
  enabled: boolean;
  concept_id?: string;
  nodes: GraphNode[];
  relationships: { type: string; start: string; end: string }[];
  error?: string;
}

/** 项目涉及的概念及知识来源（GET /knowledge/graph/projects/{id}） */
export interface GraphProjectResult {
  enabled: boolean;
  concepts: { concept_id: string; name: string; articles: string[] }[];
  error?: string;
}

/** 任务执行血缘（GET /knowledge/graph/tasks/{id}） */
export interface GraphTaskResult {
  enabled: boolean;
  task: Record<string, unknown> | null;
  subtasks: Record<string, unknown>[];
  agents: Record<string, unknown>[];
  files: Record<string, unknown>[];
  error?: string;
}

/** 全量重建图投影（POST /knowledge/graph/rebuild，仅管理员） */
export interface GraphRebuildResult {
  enabled: boolean;
  reason?: string;
  error?: string;
  concepts?: number;
  articles?: number;
  evidence?: number;
  described_by?: number;
  supported_by?: number;
  tasks?: number;
  subtasks?: number;
  agents?: number;
  files?: number;
}

export interface Message {
  id: string;
  msg_id: string;
  session_id: string;
  sender_id: string;
  receiver_id: string;
  performative: string;
  content: Record<string, unknown>;
  in_reply_to: string | null;
  timestamp: string;
}

/** 动态成团：一个议题（DAG 层）的协商结论 */
export interface GroupLevel {
  level: number;
  status: 'formed' | 'fallback' | 'interrupted' | string;
  consensus: string;
  assignments: Record<string, { agent_id: string | null; source: string; confidence?: number }>;
  fallback_nodes?: string[];
  rounds?: number;
  llm_calls?: number;
  joined?: string[];
  confirmed?: string[];
  reason?: string;
}

/** 动态成团：一个任务对应一个群 */
export interface AgentGroup {
  id: string;
  task_id: string;
  protocol: string | null;
  status: string;
  round: number;
  max_rounds: number;
  llm_calls: number;
  fallback_levels: number;
  levels: GroupLevel[];
  created_at: string | null;
  closed_at: string | null;
  members: {
    agent_id: string;
    agent_name: string;
    agent_type: string;
    role: string;
    status: string;
    speaks: number;
  }[];
  help?: {
    round: number;
    node_id: string;
    failed_agent: string;
    asked: string[];
    willing: string[];
    helper: string | null;
  }[];
}

export interface GroupMessage {
  id: string;
  msg_id: string;
  sender_id: string;
  sender_name: string;
  sender_type: string;
  performative: string;
  content: Record<string, unknown>;
  round: number | null;
  timestamp: string;
}

export interface AgentGroupDetail extends AgentGroup {
  messages: GroupMessage[];
}

export interface SkillConfig {
  id: string;
  name: string;
  display_name: string;
  description: string;
  enabled: boolean;
  content: string;
  config: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

export interface FileInfo {
  path: string;
  size: number;
  // 产物来源：哪些节点写了这个文件、语法是否通过、是否被多节点争抢
  owners?: string[];
  valid?: boolean;
  syntax_error?: string;
  conflict?: boolean;
  node?: string;
}

export interface ProjectVerifyStage {
  name: string;
  ok: boolean;
  errors?: string[];
  warnings?: string[];
  skipped?: string;
}

export interface ProjectVerify {
  ok?: boolean;
  language?: string;
  duration_ms?: number;
  stages?: ProjectVerifyStage[];
  broken_files?: string[];
  errors?: string[];
  warnings?: string[];
  // 验证强度不足的原因（如"未安装 TypeScript，没做类型检查"）
  degraded?: string[];
}

export interface ProjectStatusDetail {
  outcome?: 'completed' | 'failed' | 'cancelled';
  task_id?: string;
  completed_nodes?: number;
  total_nodes?: number;
  saved_files?: number;
  message?: string;
  failed_nodes?: { node: string; description: string; error?: string }[];
  // 编译不过、但不属于本次任务的产物（上一轮遗留）：修复轮修不到，只能手动处理
  legacy_broken_files?: string[];
  // 本次任务里产出坏文件的节点（broken 项目可以只重跑这些节点）
  broken_nodes?: string[];
  broken_files?: string[];
  // 验证强度不足（没装 tsc、缺依赖、语言暂不支持…）：不等于"验证通过"
  verify_degraded?: string[];
  // 文件被手动改过，上次验证结论对应的是旧内容
  verify_stale?: boolean;
  verified_at?: string;
}

export interface Project {
  id: string;
  name: string;
  description?: string;
  files: FileInfo[];
  file_count: number;
  total_size: number;
  created_at: string;
  // building / partial / ready / broken
  status?: string;
  status_detail?: ProjectStatusDetail;
  verify?: ProjectVerify;
}

/** 项目资源级 ACL（read < write < manage，支持带过期时间的临时授权） */
export interface ProjectAclItem {
  id: string;
  grantee_type: 'user' | 'role';
  grantee_id: string;
  perm: 'read' | 'write' | 'manage' | string;
  /** 操作白名单；空数组表示该层级下全部操作 */
  actions?: string[];
  /** 生效起始时间（空=立即生效） */
  not_before?: string;
  expires_at: string;
  /** 当前是否处于生效窗口内 */
  active?: boolean;
}
