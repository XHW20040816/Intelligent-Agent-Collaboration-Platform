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
  api_key_masked: string;
  capabilities: AgentCapability[];
  description: string;
  status: 'online' | 'offline' | 'busy' | 'error';
  endpoint: string;
  registered_at: string;
  last_heartbeat?: string;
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
  nodes: { node_id: string; agent_type: string; description: string; dependencies: string[] }[];
  edges: { source: string; target: string; data_type: string }[];
}

export interface Task {
  id: string;
  intent_id: string;
  dag: TaskDAG;
  subtasks: SubTask[];
  status: string;
  created_at: string;
}

export interface Config {
  mode: 'demo' | 'normal';
}

export interface KnowledgeStats {
  total_documents: number;
  collection_name: string;
  persist_dir: string;
}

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
  created_at: string;
  updated_at: string;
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
}

export interface Project {
  id: string;
  name: string;
  description?: string;
  files: FileInfo[];
  file_count: number;
  total_size: number;
  created_at: string;
}
