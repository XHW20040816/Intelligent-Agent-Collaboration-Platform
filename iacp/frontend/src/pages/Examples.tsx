import { useState } from 'react';
import {
  Card,
  Typography,
  Tag,
  Space,
  Divider,
  Collapse,
  Button,
  Input,
  Tabs,
  Badge,
  Tooltip,
  Row,
  Col,
} from 'antd';
import {
  CodeOutlined,
  SafetyOutlined,
  ExperimentOutlined,
  FileTextOutlined,
  SyncOutlined,
  ThunderboltOutlined,
  CloudServerOutlined,
  CopyOutlined,
  SearchOutlined,
  QuestionCircleOutlined,
} from '@ant-design/icons';
import type { TabsProps } from 'antd';

const { Text, Title, Paragraph } = Typography;

export interface ExampleIntent {
  id: string;
  type: string;
  label: string;
  icon: React.ReactNode;
  scenario: string;
  userInput: string;
  description: string;
  suitableFor: string;
  tips: string[];
  output: ExampleOutput;
}

interface SubtaskItem {
  node_id: string;
  agent_type: string;
  description: string;
  dependencies: string[];
}

interface SemanticContext {
  domain: string;
  terms: Record<string, string>;
  constraints: string[];
  confidence: number;
}

interface ExampleOutput {
  intent_type: string;
  target_description: string;
  requirements: string[];
  constraints: Record<string, string | number>;
  subtasks: SubtaskItem[];
  confidence: number;
  semantic_context: SemanticContext;
}

const EXAMPLES: ExampleIntent[] = [
  {
    id: 'code_generation',
    type: 'code_generation',
    label: '代码生成',
    icon: <CodeOutlined />,
    scenario: 'Web 后端 API',
    userInput:
      '帮我用 FastAPI 写一个用户管理模块，包含注册、登录、获取个人信息接口，用 JWT 做身份认证，数据存 PostgreSQL。',
    description:
      '适用于需要从零生成业务代码的场景。您可以指定技术栈、框架和数据库，系统会自动拆分子任务并分发到对应智能体执行。',
    suitableFor: '新建模块、CRUD 接口、数据模型、认证鉴权等后端开发任务',
    tips: [
      '明确指定框架（如 FastAPI / Flask / Spring Boot）可获得更精准的代码',
      '务必说明数据存储方式（PostgreSQL / MySQL / SQLite）',
      '如有特殊约束（安全合规、性能要求）一并提出',
    ],
    output: {
      intent_type: 'code_generation',
      target_description:
        '基于 FastAPI 的用户管理模块，含注册/登录/个人信息接口，JWT 认证，PostgreSQL 存储',
      requirements: [
        'POST /register — 用户注册，密码 bcrypt 哈希',
        'POST /login — 用户登录，返回 JWT access_token',
        'GET /me — 获取当前登录用户个人信息',
        'JWT Bearer Token 认证中间件',
      ],
      constraints: {
        language: 'python',
        framework: 'fastapi',
        database: 'postgresql',
        auth: 'jwt',
      },
      subtasks: [
        {
          node_id: '1',
          agent_type: 'code_agent',
          description: '定义 User 数据模型 (SQLAlchemy ORM) 及数据库迁移',
          dependencies: [],
        },
        {
          node_id: '2',
          agent_type: 'code_agent',
          description: '实现 /register 注册接口，含参数校验和密码哈希',
          dependencies: ['1'],
        },
        {
          node_id: '3',
          agent_type: 'code_agent',
          description: '实现 /login 登录接口，生成并返回 JWT Token',
          dependencies: ['1'],
        },
        {
          node_id: '4',
          agent_type: 'code_agent',
          description: '实现 JWT 认证依赖注入及 /me 个人信息接口',
          dependencies: ['3'],
        },
        {
          node_id: '5',
          agent_type: 'test_agent',
          description: '为注册、登录、个人信息接口编写 pytest 单元测试',
          dependencies: ['2', '3', '4'],
        },
      ],
      confidence: 0.94,
      semantic_context: {
        domain: 'web_backend',
        terms: {
          JWT: 'JSON Web Token 无状态身份认证',
          bcrypt: '密码哈希算法，防止明文存储',
          CRUD: 'Create/Read/Update/Delete 标准数据操作',
        },
        constraints: [
          '密码长度至少 8 位，含大小写字母和数字',
          'JWT 过期时间 30 分钟',
          '接口响应时间 < 200ms',
        ],
        confidence: 0.91,
      },
    },
  },
  {
    id: 'code_review',
    type: 'code_review',
    label: '代码审查',
    icon: <SafetyOutlined />,
    scenario: '安全与性能审查',
    userInput:
      '审查 src/services/order_service.py 的代码，关注 SQL 注入风险、事务处理是否正确，以及是否有性能问题。',
    description:
      '适用于对已有代码进行质量把关。系统会从安全漏洞、事务正确性和性能瓶颈三个维度进行审查，输出分级报告。',
    suitableFor: '代码质量检查、安全审计、性能分析、上线前 Review',
    tips: [
      '指定具体文件路径能让审查更聚焦',
      '可附上关注点（SQL 注入 / XSS / 并发 / 内存泄漏等）',
      '审查报告按 Critical/High/Medium/Low 分级',
    ],
    output: {
      intent_type: 'code_review',
      target_description: '对 src/services/order_service.py 进行安全、事务和性能审查',
      requirements: [
        '检查是否存在 SQL 注入风险，特别是拼接 SQL 的地方',
        '验证数据库事务边界是否正确（commit/rollback）',
        '识别 N+1 查询等性能问题',
        '输出结构化审查报告',
      ],
      constraints: { language: 'python', target_file: 'src/services/order_service.py' },
      subtasks: [
        {
          node_id: '1',
          agent_type: 'review_agent',
          description: '扫描 SQL 注入风险点（字符串拼接、未参数化查询）',
          dependencies: [],
        },
        {
          node_id: '2',
          agent_type: 'review_agent',
          description: '审查事务处理逻辑：边界是否正确，异常时是否回滚',
          dependencies: [],
        },
        {
          node_id: '3',
          agent_type: 'review_agent',
          description: '分析 ORM 查询模式，检测 N+1 问题及索引缺失',
          dependencies: [],
        },
      ],
      confidence: 0.89,
      semantic_context: {
        domain: 'code_quality',
        terms: {
          'SQL 注入': '攻击者通过输入恶意 SQL 片段篡改数据库查询',
          'N+1 查询': 'ORM 中循环内逐条查询导致的性能反模式',
          事务边界: '数据库操作的原子性范围，确保数据一致性',
        },
        constraints: [
          '所有数据库查询必须使用参数化',
          '事务失败时必须完整回滚',
          '审查结果按严重程度分级 (Critical/High/Medium/Low)',
        ],
        confidence: 0.87,
      },
    },
  },
  {
    id: 'test_generation',
    type: 'test_generation',
    label: '测试生成',
    icon: <ExperimentOutlined />,
    scenario: '单元测试覆盖',
    userInput:
      '给 utils/validators.py 里的所有校验函数写单元测试，覆盖率要达到 90%，包含边界值和异常输入。',
    description:
      '适用于为现有代码补充测试。系统会先分析可测试函数，再生成正常值、边界值和异常输入三类用例，最后验证覆盖率是否达标。',
    suitableFor: '补充单测、提升覆盖率、回归测试、接口测试',
    tips: [
      '指定目标文件或模块路径',
      '设定覆盖率目标（建议 ≥ 85%）',
      '明确测试框架（pytest / Jest / JUnit）',
      '可要求包含边界值和异常输入用例',
    ],
    output: {
      intent_type: 'test_generation',
      target_description: '为 utils/validators.py 编写全面单元测试，覆盖率 ≥90%',
      requirements: [
        '覆盖所有公开校验函数',
        '包含正常输入、边界值、异常输入三类用例',
        '使用 pytest 框架',
        '行覆盖率 ≥ 90%',
      ],
      constraints: { language: 'python', framework: 'pytest', min_coverage: 0.9 },
      subtasks: [
        {
          node_id: '1',
          agent_type: 'code_agent',
          description: '分析 utils/validators.py 提取所有可测试函数签名',
          dependencies: [],
        },
        {
          node_id: '2',
          agent_type: 'test_agent',
          description: '编写正常输入测试用例',
          dependencies: ['1'],
        },
        {
          node_id: '3',
          agent_type: 'test_agent',
          description: '编写边界值测试用例（空字符串、None、极大值等）',
          dependencies: ['1'],
        },
        {
          node_id: '4',
          agent_type: 'test_agent',
          description: '编写异常输入测试用例（类型错误、格式错误等）',
          dependencies: ['1'],
        },
        {
          node_id: '5',
          agent_type: 'review_agent',
          description: '运行覆盖率检查，验证 ≥90%，输出缺失行报告',
          dependencies: ['2', '3', '4'],
        },
      ],
      confidence: 0.92,
      semantic_context: {
        domain: 'software_testing',
        terms: {
          边界值测试: '针对输入有效范围边界及边界外值设计测试用例',
          覆盖率: '测试代码执行时覆盖被测试代码行数的比例',
          fixture: 'pytest 中用于准备测试环境和数据的装饰器',
        },
        constraints: [
          '每函数至少 3 类测试用例',
          '使用 parametrize 减少重复',
          '覆盖率使用 pytest-cov 测量',
        ],
        confidence: 0.9,
      },
    },
  },
  {
    id: 'doc_generation',
    type: 'doc_generation',
    label: '文档生成',
    icon: <FileTextOutlined />,
    scenario: 'API 文档自动化',
    userInput:
      '为整个项目生成 API 文档，基于代码中的 docstring 和 FastAPI 路由定义，输出 Markdown 格式。',
    description:
      '适用于为项目快速生成或更新技术文档。系统会扫描路由、提取 docstring，生成包含参数说明和使用示例的结构化文档。',
    suitableFor: 'API 文档、README、接口说明、部署文档',
    tips: [
      '代码中写好 docstring 能大幅提升文档质量',
      '指定输出格式（Markdown / OpenAPI / HTML）',
      '可按模块分组组织文档结构',
    ],
    output: {
      intent_type: 'doc_generation',
      target_description: '基于代码 docstring 和路由定义生成项目 API 文档 (Markdown)',
      requirements: [
        '扫描所有 FastAPI 路由端点',
        '提取 docstring 中的参数说明、返回值说明',
        '生成 Markdown 格式文档，含请求/响应示例',
        '按模块分组组织文档结构',
      ],
      constraints: { language: 'python', framework: 'fastapi', output_format: 'markdown' },
      subtasks: [
        {
          node_id: '1',
          agent_type: 'code_agent',
          description: '扫描项目路由文件，收集所有 API 端点元信息',
          dependencies: [],
        },
        {
          node_id: '2',
          agent_type: 'doc_agent',
          description: '提取各端点 docstring 并生成参数/返回值说明',
          dependencies: ['1'],
        },
        {
          node_id: '3',
          agent_type: 'doc_agent',
          description: '按模块生成结构化 Markdown 文档',
          dependencies: ['2'],
        },
        {
          node_id: '4',
          agent_type: 'review_agent',
          description: '审查文档完整性，确保所有端点都有文档覆盖',
          dependencies: ['3'],
        },
      ],
      confidence: 0.9,
      semantic_context: {
        domain: 'technical_writing',
        terms: {
          docstring: 'Python 函数/类/模块的文档字符串，用于描述用途和用法',
          OpenAPI: 'RESTful API 标准描述规范，FastAPI 自动生成',
          Markdown: '轻量级标记语言，用于格式化文档',
        },
        constraints: [
          '文档需包含请求参数、请求体、响应模型说明',
          '每个端点需附带 curl 示例',
          '文档按 REST 资源分组',
        ],
        confidence: 0.88,
      },
    },
  },
  {
    id: 'full_cycle',
    type: 'full_cycle',
    label: '全流程开发',
    icon: <SyncOutlined spin />,
    scenario: '从零实现完整功能',
    userInput:
      '我要做一个 Todo 列表应用的后端，用 Flask + SQLite，需要增删改查 todo 项、标记完成/未完成，写完代码后要做测试和代码审查。',
    description:
      '适用于端到端的完整开发任务。系统会依次执行编码、测试、审查、文档生成，覆盖软件开发生命周期的全过程。',
    suitableFor: '新项目从零搭建、完整模块开发、一站式交付',
    tips: [
      '描述完整的业务需求和验收标准',
      '系统会自动分配编码→测试→审查→文档四个阶段',
      '适合一次交付可直接上线的代码',
    ],
    output: {
      intent_type: 'full_cycle',
      target_description: 'Flask + SQLite 的 Todo 列表后端全流程开发（编码→测试→审查）',
      requirements: [
        'CRUD 操作：新建、查看列表、查看详情、更新、删除',
        '标记 Todo 项为已完成/未完成',
        '数据持久化到 SQLite',
        'pytest 测试覆盖所有 API',
        '代码审查确保质量',
      ],
      constraints: { language: 'python', framework: 'flask', database: 'sqlite' },
      subtasks: [
        {
          node_id: '1',
          agent_type: 'code_agent',
          description: '定义 Todo 数据模型及 SQLite 初始化',
          dependencies: [],
        },
        {
          node_id: '2',
          agent_type: 'code_agent',
          description: '实现 CRUD API 路由 (Blueprint)',
          dependencies: ['1'],
        },
        {
          node_id: '3',
          agent_type: 'code_agent',
          description: '实现标记完成/未完成的 PATCH 端点',
          dependencies: ['2'],
        },
        {
          node_id: '4',
          agent_type: 'test_agent',
          description: '编写 API 集成测试覆盖所有端点',
          dependencies: ['2', '3'],
        },
        {
          node_id: '5',
          agent_type: 'review_agent',
          description: '审查代码：路由设计、错误处理、SQL 安全性',
          dependencies: ['2', '3'],
        },
        {
          node_id: '6',
          agent_type: 'doc_agent',
          description: '生成 API 使用说明文档',
          dependencies: ['2', '3'],
        },
      ],
      confidence: 0.93,
      semantic_context: {
        domain: 'web_backend',
        terms: {
          Blueprint: 'Flask 中组织路由的模块化方式',
          CRUD: 'Create/Read/Update/Delete 标准数据操作',
          集成测试: '测试完整 API 请求-响应流程，不 mock 数据库',
        },
        constraints: [
          '遵循 Flask 最佳实践',
          '使用 Flask-SQLAlchemy 简化 ORM',
          '错误返回统一 JSON 格式',
          '测试覆盖率 ≥ 85%',
        ],
        confidence: 0.92,
      },
    },
  },
  {
    id: 'devops',
    type: 'code_generation',
    label: '基础设施编排',
    icon: <CloudServerOutlined />,
    scenario: 'Docker Compose 微服务部署',
    userInput:
      '帮我用 Docker Compose 编排一个微服务环境，包含 FastAPI 应用 + PostgreSQL + Redis，并写健康检查端点。',
    description:
      '适用于 DevOps 和基础设施场景。系统会生成 Dockerfile、compose 配置和健康检查代码，支持容器化部署。',
    suitableFor: '容器化部署、微服务编排、基础设施即代码、CI/CD 配置',
    tips: ['列出所有需要的服务组件', '说明服务间依赖关系', '可要求编写部署文档和启动脚本'],
    output: {
      intent_type: 'code_generation',
      target_description: 'Docker Compose 编排微服务环境：FastAPI + PostgreSQL + Redis，含健康检查',
      requirements: [
        'Dockerfile 构建 FastAPI 应用镜像',
        'docker-compose.yml 编排三服务',
        'FastAPI 健康检查端点 /health',
        'PostgreSQL 和 Redis 连接配置',
      ],
      constraints: { language: 'python', framework: 'fastapi', infra: 'docker-compose' },
      subtasks: [
        {
          node_id: '1',
          agent_type: 'code_agent',
          description: '编写 FastAPI Dockerfile（多阶段构建）',
          dependencies: [],
        },
        {
          node_id: '2',
          agent_type: 'code_agent',
          description: '编写 docker-compose.yml 定义三个服务及网络',
          dependencies: [],
        },
        {
          node_id: '3',
          agent_type: 'code_agent',
          description: '实现 /health 健康检查端点（检查 DB 和 Redis 连通性）',
          dependencies: [],
        },
        {
          node_id: '4',
          agent_type: 'doc_agent',
          description: '编写部署说明文档',
          dependencies: ['1', '2'],
        },
      ],
      confidence: 0.92,
      semantic_context: {
        domain: 'devops',
        terms: {
          'Docker Compose': '多容器 Docker 应用编排工具',
          健康检查: '监控服务运行状态，自动检测故障端点',
          多阶段构建: 'Docker 镜像构建优化策略，减小最终镜像体积',
        },
        constraints: [
          '服务间通信使用 Docker 内部网络',
          'PostgreSQL 数据持久化使用 volume',
          '/health 端点需返回各依赖状态',
        ],
        confidence: 0.9,
      },
    },
  },
  {
    id: 'data_engineering',
    type: 'code_generation',
    label: '数据处理',
    icon: <ThunderboltOutlined />,
    scenario: 'ETL 数据管道',
    userInput:
      '写一个 ETL 脚本，从 CSV 文件读取销售数据，清洗后写入 MySQL，用 pandas 处理，并生成数据质量报告。',
    description:
      '适用于数据工程场景。系统会生成完整的 ETL 管道代码，包含数据清洗、数据库写入和质量监控。',
    suitableFor: '数据迁移、数据清洗、报表生成、数据管道搭建',
    tips: [
      '说明数据源格式和目标存储',
      '指定数据清洗规则（去重、缺失值处理等）',
      '可要求生成数据质量报告',
    ],
    output: {
      intent_type: 'code_generation',
      target_description: '基于 pandas 的 ETL 脚本：CSV→清洗→MySQL，含数据质量报告',
      requirements: [
        '从 CSV 读取销售数据',
        '数据清洗：去重、缺失值处理、类型转换',
        '写入 MySQL 目标表',
        '生成数据质量报告（行数、缺失率、异常值）',
      ],
      constraints: { language: 'python', library: 'pandas', database: 'mysql' },
      subtasks: [
        {
          node_id: '1',
          agent_type: 'code_agent',
          description: '实现 CSV 读取和 DataFrame 构建逻辑',
          dependencies: [],
        },
        {
          node_id: '2',
          agent_type: 'code_agent',
          description: '实现数据清洗：去重、fillna、dtype 转换',
          dependencies: ['1'],
        },
        {
          node_id: '3',
          agent_type: 'code_agent',
          description: '实现 MySQL 写入 (SQLAlchemy + to_sql)',
          dependencies: ['2'],
        },
        {
          node_id: '4',
          agent_type: 'code_agent',
          description: '生成数据质量报告（控制台 + 日志文件输出）',
          dependencies: ['2'],
        },
        {
          node_id: '5',
          agent_type: 'test_agent',
          description: '验证 ETL 流程端到端正确性',
          dependencies: ['3', '4'],
        },
      ],
      confidence: 0.91,
      semantic_context: {
        domain: 'data_engineering',
        terms: {
          ETL: 'Extract/Transform/Load 数据抽取-转换-加载流程',
          DataFrame: 'pandas 核心二维数据结构',
          to_sql: 'pandas 写入数据库的方法',
        },
        constraints: [
          '支持增量写入（append 模式）',
          '缺失率 > 30% 的列需告警',
          '异常值使用 IQR 方法检测',
        ],
        confidence: 0.89,
      },
    },
  },
  {
    id: 'fuzzy',
    type: 'code_generation',
    label: '智能推断',
    icon: <QuestionCircleOutlined />,
    scenario: '简短/模糊输入',
    userInput: '帮我写个登录',
    description:
      '即使您只给出简短描述，系统也能根据上下文推断意图并生成合理的任务规划。但置信度较低，建议补充更多细节以获得更精确的结果。',
    suitableFor: '快速原型、场景探索、低门槛试用',
    tips: [
      '简短输入会得到较低置信度的推断',
      '建议至少指定技术栈和框架',
      '可以逐步补充细节，系统会迭代优化',
    ],
    output: {
      intent_type: 'code_generation',
      target_description: '实现用户登录功能',
      requirements: ['用户凭据验证接口', '登录成功后返回身份令牌'],
      constraints: { language: 'python', framework: 'fastapi' },
      subtasks: [
        {
          node_id: '1',
          agent_type: 'code_agent',
          description: '实现登录接口：验证用户名密码，返回 Token',
          dependencies: [],
        },
      ],
      confidence: 0.55,
      semantic_context: {
        domain: 'software_development',
        terms: {},
        constraints: ['需要用户进一步澄清技术栈和认证方式'],
        confidence: 0.5,
      },
    },
  },
];

const INTENT_TYPE_MAP: Record<string, { label: string; color: string; desc: string }> = {
  code_generation: {
    label: '代码生成',
    color: 'blue',
    desc: '生成可运行的业务代码，支持多种语言和框架',
  },
  code_review: { label: '代码审查', color: 'purple', desc: '对代码进行安全、性能和最佳实践审查' },
  test_generation: {
    label: '测试生成',
    color: 'green',
    desc: '生成单元测试代码，确保覆盖率和质量',
  },
  doc_generation: { label: '文档生成', color: 'orange', desc: '基于代码自动生成 API 和技术文档' },
  full_cycle: { label: '全流程', color: 'red', desc: '编码→测试→审查→文档一站式完成' },
};

const AGENT_TYPE_MAP: Record<string, string> = {
  code_agent: '代码智能体',
  test_agent: '测试智能体',
  review_agent: '审查智能体',
  doc_agent: '文档智能体',
};

interface ExamplesProps {
  /** 示例库：默认内置 8 条；需要自定义示例集（或注入边界数据）时可覆盖 */
  examples?: ExampleIntent[];
}

export default function Examples({ examples = EXAMPLES }: ExamplesProps) {
  const [search, setSearch] = useState('');
  const [activeTab, setActiveTab] = useState('browse');

  const filtered = examples.filter(
    (e) =>
      !search ||
      e.userInput.includes(search) ||
      e.scenario.includes(search) ||
      e.label.includes(search) ||
      e.type.includes(search),
  );

  const renderExampleCard = (example: ExampleIntent, index: number) => (
    <Card
      key={example.id}
      style={{ marginBottom: 24 }}
      title={
        <Space size={12}>
          <Badge count={index + 1} style={{ backgroundColor: '#8a6540' }} />
          <span style={{ fontSize: 18 }}>{example.icon}</span>
          <Text strong style={{ fontSize: 16 }}>
            {example.label}
          </Text>
          <Tag color={INTENT_TYPE_MAP[example.type]?.color || 'default'}>
            {INTENT_TYPE_MAP[example.type]?.label || example.type}
          </Tag>
          <Tag>{example.scenario}</Tag>
        </Space>
      }
      extra={
        <Tooltip title="复制示例输入">
          <Button
            size="small"
            icon={<CopyOutlined />}
            onClick={() => {
              navigator.clipboard.writeText(example.userInput);
            }}
          >
            复制输入
          </Button>
        </Tooltip>
      }
    >
      {/* 用户输入 */}
      <div
        style={{
          marginBottom: 16,
          padding: '12px 16px',
          background: '#f3eee2',
          borderRadius: 8,
          borderLeft: '4px solid #8a6540',
        }}
      >
        <Text type="secondary" style={{ fontSize: 12, marginBottom: 4, display: 'block' }}>
          用户输入
        </Text>
        <Text style={{ fontSize: 15, fontStyle: 'italic' }}>{example.userInput}</Text>
      </div>

      {/* 场景描述和适用场景 */}
      <Row gutter={16} style={{ marginBottom: 16 }}>
        <Col span={12}>
          <Card
            size="small"
            title={
              <Text strong style={{ fontSize: 13 }}>
                场景说明
              </Text>
            }
          >
            <Paragraph style={{ fontSize: 13, marginBottom: 0, color: '#5c564a' }}>
              {example.description}
            </Paragraph>
          </Card>
        </Col>
        <Col span={12}>
          <Card
            size="small"
            title={
              <Text strong style={{ fontSize: 13 }}>
                适用场景
              </Text>
            }
          >
            <Text style={{ fontSize: 13, color: '#5c564a' }}>{example.suitableFor}</Text>
          </Card>
        </Col>
      </Row>

      {/* 使用技巧 */}
      <Card
        size="small"
        title={
          <Text strong style={{ fontSize: 13 }}>
            使用技巧
          </Text>
        }
        style={{ marginBottom: 16 }}
      >
        <ul style={{ margin: 0, paddingLeft: 20, fontSize: 13, color: '#5c564a' }}>
          {example.tips.map((tip, i) => (
            <li key={i} style={{ marginBottom: 4 }}>
              {tip}
            </li>
          ))}
        </ul>
      </Card>

      {/* 解析结果 */}
      <Collapse
        size="small"
        items={[
          {
            key: 'parsed',
            label: (
              <Space>
                <Text strong>查看解析结果</Text>
                <Tag color="blue" style={{ fontSize: 11 }}>
                  子任务 × {example.output.subtasks.length}
                </Tag>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  置信度 {(example.output.confidence * 100).toFixed(0)}%
                </Text>
              </Space>
            ),
            children: <ParsedOutputView output={example.output} />,
          },
        ]}
      />
    </Card>
  );

  const tabItems: TabsProps['items'] = [
    {
      key: 'browse',
      label: '浏览示例',
      children: (
        <>
          <div style={{ marginBottom: 16, display: 'flex', gap: 12, flexWrap: 'wrap' }}>
            <Input
              placeholder="搜索示例...（输入关键词、技术栈或场景）"
              prefix={<SearchOutlined />}
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              allowClear
              style={{ maxWidth: 420 }}
            />
            <Text type="secondary" style={{ lineHeight: '32px' }}>
              共 {filtered.length} / {examples.length} 个示例
            </Text>
          </div>
          {filtered.length === 0 ? (
            <div style={{ textAlign: 'center', padding: 60, color: '#6b6455' }}>
              <QuestionCircleOutlined
                style={{ fontSize: 40, marginBottom: 12, display: 'block' }}
              />
              <Text>未找到匹配的示例，请尝试其他关键词</Text>
            </div>
          ) : (
            filtered.map((e, i) => renderExampleCard(e, i))
          )}
        </>
      ),
    },
    {
      key: 'quickstart',
      label: '快速上手',
      children: (
        <div style={{ maxWidth: 720 }}>
          <Title level={4}>如何使用 IACP 平台？</Title>

          <Divider orientation="left">第 1 步：输入意图</Divider>
          <Paragraph style={{ fontSize: 14, color: '#5c564a' }}>
            用自然语言描述您想要的软件开发任务。比如{' '}
            <Text code>"帮我用 FastAPI 写一个用户管理模块"</Text>。
            系统会自动理解您的需求，解析为结构化的任务规划。
          </Paragraph>
          <Paragraph style={{ fontSize: 14, color: '#5c564a' }}>
            一个好的意图描述应该包含：<Text strong>做什么</Text>、<Text strong>用什么技术栈</Text>、
            <Text strong>有什么约束</Text>。
          </Paragraph>

          <Divider orientation="left">第 2 步：查看解析结果</Divider>
          <Paragraph style={{ fontSize: 14, color: '#5c564a' }}>
            系统解析后，您可以在意图页面查看：意图类型、目标描述、子任务拆分、语义上下文（术语解释和非功能约束）。
            确认无误后点击<Text strong>"创建任务"</Text>。
          </Paragraph>

          <Divider orientation="left">第 3 步：执行与监控</Divider>
          <Paragraph style={{ fontSize: 14, color: '#5c564a' }}>
            在<Text code>执行监控</Text>页面点击<Text strong>"执行"</Text>按钮启动任务。
            左侧查看任务列表和子任务状态，右侧"执行日志"面板实时显示执行进度。 在
            <Text code>任务编排</Text>页面可查看 DAG 可视化图。
          </Paragraph>

          <Divider orientation="left">第 4 步：查看结果</Divider>
          <Paragraph style={{ fontSize: 14, color: '#5c564a' }}>
            执行完成后，在<Text code>任务编排</Text>页面点击"DAG"按钮查看子任务输出代码。 在
            <Text code>消息日志</Text>页面查看智能体之间的通信记录。 产物会自动索引到
            <Text code>知识库</Text>供后续检索。
          </Paragraph>

          <Divider />

          <Title level={5} style={{ marginTop: 24 }}>
            意图类型说明
          </Title>
          <Row gutter={[12, 12]}>
            {Object.entries(INTENT_TYPE_MAP).map(([key, info]) => (
              <Col xs={24} sm={12} key={key}>
                <Card size="small">
                  <Space>
                    <Tag color={info.color} style={{ fontSize: 13 }}>
                      {info.label}
                    </Tag>
                    <Text style={{ fontSize: 13, color: '#5c564a' }}>{info.desc}</Text>
                  </Space>
                </Card>
              </Col>
            ))}
          </Row>

          <Title level={5} style={{ marginTop: 24 }}>
            智能体类型说明
          </Title>
          <Row gutter={[12, 12]}>
            {Object.entries(AGENT_TYPE_MAP).map(([key, name]) => (
              <Col xs={24} sm={12} key={key}>
                <Card size="small">
                  <Space>
                    <Text code style={{ fontSize: 12 }}>
                      {key}
                    </Text>
                    <Text style={{ fontSize: 13, color: '#5c564a' }}>{name}</Text>
                  </Space>
                </Card>
              </Col>
            ))}
          </Row>
        </div>
      ),
    },
  ];

  return (
    <div>
      <div className="page-art" style={{ backgroundImage: "url('/art/gen/examples.jpg')" }}>
        <div className="page-art-content">
          <div className="page-art-kicker">Gallery · 陶绘图谱</div>
          <h2 className="page-art-title">意图示例</h2>
          <p className="page-art-sub">
            如展柜中的红绘陶器，一器一典——各场景的意图示例皆可复制至「意图提交」直接试炼。
          </p>
        </div>
      </div>

      {/* 示例提示词已纳入界面翻译层；词条见 locales/uiText.ts */}
      <Tabs activeKey={activeTab} onChange={setActiveTab} items={tabItems} size="large" />
    </div>
  );
}

/** 解析结果的子组件 */
function ParsedOutputView({ output }: { output: ExampleOutput }) {
  const subtasks = output.subtasks;
  const semantic = output.semantic_context;
  const terms = semantic.terms || {};
  const constraints = semantic.constraints || [];
  const outputConstraints = output.constraints;

  return (
    <div style={{ padding: '4px 0' }}>
      {/* 目标描述 */}
      <div style={{ marginBottom: 12 }}>
        <Text type="secondary" style={{ fontSize: 12 }}>
          目标描述
        </Text>
        <div style={{ fontSize: 14, color: '#33302b', marginTop: 2 }}>
          {output.target_description}
        </div>
      </div>

      {/* 约束条件 */}
      {Object.keys(outputConstraints).length > 0 && (
        <div style={{ marginBottom: 12 }}>
          <Text type="secondary" style={{ fontSize: 12 }}>
            技术约束
          </Text>
          <div style={{ marginTop: 4 }}>
            <Space size={[4, 4]} wrap>
              {Object.entries(outputConstraints).map(([k, v]) => (
                <Tag key={k} color="geekblue">
                  {k}: {v}
                </Tag>
              ))}
            </Space>
          </div>
        </div>
      )}

      {/* 语义上下文 */}
      {(semantic.domain || Object.keys(terms).length > 0 || constraints.length > 0) && (
        <div
          style={{
            marginBottom: 12,
            padding: 12,
            background: '#f3eee2',
            borderRadius: 8,
            border: '1px solid #e0d8c5',
          }}
        >
          <Text strong style={{ fontSize: 13 }}>
            语义上下文
          </Text>

          {semantic.domain && (
            <div style={{ marginTop: 8, display: 'flex', gap: 8, alignItems: 'center' }}>
              <Text style={{ fontSize: 13 }}>领域：</Text>
              <Tag color="geekblue">{semantic.domain}</Tag>
              <Text type="secondary" style={{ fontSize: 12 }}>
                (置信度 {`${(semantic.confidence * 100).toFixed(0)}%`})
              </Text>
            </div>
          )}

          {Object.keys(terms).length > 0 && (
            <div style={{ marginTop: 8 }}>
              <Text style={{ fontSize: 13 }}>术语解释：</Text>
              <Space size={[4, 4]} wrap style={{ marginTop: 4 }}>
                {Object.entries(terms).map(([term, def], i) => (
                  <Tag key={i} color="purple" style={{ maxWidth: 400 }} title={def}>
                    {term}: {def}
                  </Tag>
                ))}
              </Space>
            </div>
          )}

          {constraints.length > 0 && (
            <div style={{ marginTop: 8 }}>
              <Text style={{ fontSize: 13 }}>非功能约束：</Text>
              <Space size={[4, 4]} wrap style={{ marginTop: 4 }}>
                {constraints.map((c, i) => (
                  <Tag key={i} color="cyan">
                    {c}
                  </Tag>
                ))}
              </Space>
            </div>
          )}
        </div>
      )}

      {/* 需求列表 */}
      <div style={{ marginBottom: 12 }}>
        <Text type="secondary" style={{ fontSize: 12 }}>
          需求列表
        </Text>
        <ul style={{ margin: '4px 0 0', paddingLeft: 20, fontSize: 13, color: '#5c564a' }}>
          {output.requirements.map((r, i) => (
            <li key={i}>{r}</li>
          ))}
        </ul>
      </div>

      {/* 子任务拆分 */}
      <div>
        <Text type="secondary" style={{ fontSize: 12 }}>
          子任务拆分（共 {subtasks.length} 个）
        </Text>
        <div style={{ marginTop: 8 }}>
          {subtasks.map((st, i) => {
            const deps = st.dependencies;
            return (
              <div
                key={i}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 8,
                  padding: '6px 10px',
                  marginBottom: 4,
                  background: '#f0eadc',
                  borderRadius: 6,
                  border: '1px solid #e4dcc9',
                }}
              >
                <Badge count={st.node_id} size="small" style={{ backgroundColor: '#8a6540' }} />
                <Tag color="blue" style={{ fontSize: 11, marginRight: 0 }}>
                  {AGENT_TYPE_MAP[st.agent_type] || st.agent_type}
                </Tag>
                <Text style={{ fontSize: 13, flex: 1 }}>{st.description}</Text>
                {deps.length > 0 && (
                  <Tooltip title={`依赖: ${deps.join(', ')}`}>
                    <Tag color="orange" style={{ fontSize: 11 }}>
                      前置: {deps.join(', ')}
                    </Tag>
                  </Tooltip>
                )}
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
}
