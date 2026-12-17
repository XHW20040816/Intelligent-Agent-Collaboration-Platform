import { describe, expect, expectTypeOf, it } from 'vitest';
import * as typesModule from '../types';
import type {
  Agent,
  AgentGroup,
  FileInfo,
  GroupLevel,
  Intent,
  KnowledgeQueryResult,
  Project,
  ProjectStatusDetail,
  SubtaskDef,
  Task,
  TaskDAG,
} from '../types';

describe('types 模块的运行时形态', () => {
  it('只包含类型声明，运行时没有任何导出值', () => {
    expect(Object.keys(typesModule)).toEqual([]);
  });
});

describe('核心领域类型的契约', () => {
  it('Agent 覆盖能力描述与在线状态字面量', () => {
    const agent: Agent = {
      id: 'a1',
      name: '编码助手',
      type: 'coding',
      model: 'gpt',
      api_format: 'openai',
      api_key_masked: 'sk-***',
      capabilities: [
        {
          name: 'code',
          description: '写代码',
          tags: ['ts'],
          input_schema: { code: 'string' },
          output_schema: { result: 'string' },
        },
      ],
      description: '示例',
      status: 'online',
      endpoint: 'http://localhost:8000',
      registered_at: '2026-01-01T00:00:00Z',
    };
    expect(agent.status).toBe('online');
    expect(agent.capabilities[0].input_schema).toEqual({ code: 'string' });
    expectTypeOf<Agent['status']>().toEqualTypeOf<'online' | 'offline' | 'busy' | 'error'>();
    expectTypeOf<Agent['last_heartbeat']>().toEqualTypeOf<string | undefined>();
  });

  it('Intent 与 SubtaskDef 的可选字段是可选而非必填', () => {
    const subtask: SubtaskDef = {
      node_id: 'n1',
      agent_type: 'coding',
      description: '实现入口',
      dependencies: [],
    };
    const intent: Intent = {
      id: 'i1',
      user_input: '做一个博客',
      status: 'parsed',
      created_at: '2026-01-01T00:00:00Z',
      parsed: {
        intent_type: 'web',
        target_description: '博客',
        requirements: [],
        constraints: { language: 'ts', framework: 'react' },
        subtasks: [subtask],
        confidence: 0.9,
      },
    };
    expect(intent.parsed?.subtasks[0].node_id).toBe('n1');
    expectTypeOf<Intent['skill_triggers']>().toEqualTypeOf<string[] | undefined>();
    expectTypeOf<Intent['project_id']>().toEqualTypeOf<string | undefined>();
  });

  it('Task / TaskDAG 支持运行档位与执行状态扩展字段', () => {
    const dag: TaskDAG = {
      nodes: [{ node_id: 'n1', agent_type: 'coding', description: '入口', dependencies: [] }],
      edges: [{ source: 'n1', target: 'n2', data_type: 'code' }],
      project: { language: 'ts', framework: 'react', entry_points: ['src/main.tsx'] },
    };
    const task: Task = {
      id: 't1',
      intent_id: 'i1',
      dag,
      subtasks: [],
      status: 'running',
      created_at: '2026-01-01T00:00:00Z',
      runtime_profile: 'pro',
      state_version: 2,
    };
    expect(task.dag.edges[0].data_type).toBe('code');
    expect(task.runtime_profile).toBe('pro');
    expectTypeOf<Task['runtime_profile']>().toEqualTypeOf<'flash' | 'pro' | undefined>();
  });

  it('Project / FileInfo / ProjectStatusDetail 描述产物与验证结论', () => {
    const file: FileInfo = {
      path: 'src/App.tsx',
      size: 128,
      owners: ['n1'],
      valid: true,
      conflict: false,
    };
    const detail: ProjectStatusDetail = {
      outcome: 'completed',
      completed_nodes: 1,
      total_nodes: 1,
      saved_files: 1,
      verify_degraded: ['未安装 tsc'],
      verify_stale: true,
    };
    const project: Project = {
      id: 'p1',
      name: '示例项目',
      files: [file],
      file_count: 1,
      total_size: 128,
      created_at: '2026-01-01T00:00:00Z',
      status: 'ready',
      status_detail: detail,
      verify: { ok: true, stages: [{ name: 'build', ok: true }] },
    };
    expect(project.files[0].conflict).toBe(false);
    expect(project.status_detail?.outcome).toBe('completed');
    expect(project.verify?.stages?.[0].name).toBe('build');
    expectTypeOf<ProjectStatusDetail['outcome']>().toEqualTypeOf<
      'completed' | 'failed' | 'cancelled' | undefined
    >();
  });

  it('动态成团与知识检索结果的结构可用', () => {
    const level: GroupLevel = {
      level: 1,
      status: 'formed',
      consensus: '一致通过',
      assignments: { n1: { agent_id: 'a1', source: 'llm', confidence: 0.8 } },
    };
    const group: AgentGroup = {
      id: 'g1',
      task_id: 't1',
      protocol: null,
      status: 'formed',
      round: 1,
      max_rounds: 3,
      llm_calls: 2,
      fallback_levels: 0,
      levels: [level],
      created_at: null,
      closed_at: null,
      members: [
        {
          agent_id: 'a1',
          agent_name: '编码助手',
          agent_type: 'coding',
          role: 'worker',
          status: 'online',
          speaks: 1,
        },
      ],
    };
    const result: KnowledgeQueryResult = {
      query: '什么是 DAG',
      concepts: [{ id: 'c1', name: 'DAG', definition: '有向无环图', domain: 'cs' }],
      articles: [],
      evidence: [],
    };
    expect(group.levels[0].assignments.n1.agent_id).toBe('a1');
    expect(result.concepts[0].name).toBe('DAG');
    expectTypeOf<GroupLevel['status']>().toEqualTypeOf<string>();
  });
});
