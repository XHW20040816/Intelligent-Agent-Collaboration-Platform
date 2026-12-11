/**
 * 界面中文 → 英文文案表（全站运行时翻译层使用）。
 *
 * 约定：
 * - key 为渲染后的中文文本（首尾空白会被去掉），value 为英文；
 * - 只收界面文案；接口文档正文等业务内容不在此表，
 *   对应容器标注 data-i18n-ignore（示例页词条已纳入本表）；
 * - 新增页面时把可视文案补进本表即可，无需改动页面 JSX。
 */
export const EN_TEXT: Record<string, string> = {
  // ── 通用 ──────────────────────────────────────────────
  确定: 'OK',
  取消: 'Cancel',
  保存: 'Save',
  提交: 'Submit',
  删除: 'Delete',
  编辑: 'Edit',
  创建: 'Create',
  新建: 'New',
  刷新: 'Refresh',
  搜索: 'Search',
  筛选: 'Filter',
  重置: 'Reset',
  关闭: 'Close',
  详情: 'Details',
  // antd Button 会对两个汉字自动插入空格（详情 -> 详 情）
  '详 情': 'Details',
  操作: 'Actions',
  状态: 'Status',
  名称: 'Name',
  类型: 'Type',
  描述: 'Description',
  时间: 'Time',
  创建时间: 'Created',
  更新时间: 'Updated',
  暂无数据: 'No data',
  暂无: 'None',
  加载中: 'Loading',
  加载失败: 'Failed to load',
  复制: 'Copy',
  已复制: 'Copied',
  全选: 'Select all',
  导出: 'Export',
  导入: 'Import',
  上传: 'Upload',
  下载: 'Download',
  确认: 'Confirm',
  返回: 'Back',
  下一步: 'Next',
  上一步: 'Previous',
  // ── 日志/状态 ──────────────────────────────────────────
  在线: 'online',
  离线: 'offline',
  运行中: 'running',
  已完成: 'completed',
  执行中: 'running',
  失败: 'failed',
  待处理: 'pending',
  排队中: 'queued',
  已取消: 'cancelled',
  正常: 'active',
  异常: 'error',
  审批待上线: 'Approve pending',
  已禁用: 'disabled',
  启用: 'Enable',
  禁用: 'Disable',
  // ── 导航/页头 ──────────────────────────────────────────
  阿尔戈号: 'ARGO',
  智能体协作平台: 'Agent collaboration platform',
  '阿尔戈号 · 多智能体协同': 'ARGO · Multi-agent collaboration',
  仪表盘: 'Dashboard',
  智能体管理: 'Agents',
  项目列表: 'Projects',
  项目IDE: 'Project IDE',
  意图提交: 'Submit intent',
  意图管理: 'Intent records',
  任务编排: 'Task graph',
  执行监控: 'Executions',
  知识库: 'Knowledge',
  消息日志: 'Message log',
  技能配置: 'Skills',
  用户管理: 'Users',
  健康检查: 'Health',
  'API 文档': 'API docs',
  意图示例: 'Examples',
  'IACP · 智能体协作平台': 'IACP · Agent collaboration platform',
  // ── 仪表盘 ─────────────────────────────────────────────
  在线智能体: 'Agents online',
  已解析意图: 'Intents parsed',
  运行中任务: 'Tasks running',
  已完成任务: 'Tasks completed',
  项目总数: 'Projects',
  项目总大小: 'Project size',
  智能体概览: 'Agent overview',
  最近意图: 'Recent intents',
  最近项目: 'Recent projects',
  最近任务: 'Recent tasks',
  暂无意图: 'No intents yet',
  暂无项目: 'No projects yet',
  暂无任务: 'No tasks yet',
  '以自然语言意图驱动，编排多智能体协作交付软件；由四层知识体系持续沉淀经验—— RAG 找依据 · LLMWiki 整理 · Ontology 对齐业务 · Neo4j 连关系。':
    'Natural-language intents orchestrate multi-agent software delivery, while a four-layer knowledge system accumulates experience: RAG for evidence, LLMWiki for curation, Ontology for business alignment, and Neo4j for graph relations.',
  // ── 意图 ───────────────────────────────────────────────
  自然语言意图: 'Natural-language intent',
  提交意图: 'Submit intent',
  解析意图: 'Parse intent',
  意图内容: 'Intent text',
  意图类型: 'Intent type',
  置信度: 'Confidence',
  // ── 任务/执行 ──────────────────────────────────────────
  档位: 'Runtime',
  'Flash · 低延迟': 'Flash · Low latency',
  'Pro · 持久化编排': 'Pro · Durable orchestration',
  'Pro：LangGraph 持久化编排、可恢复': 'Pro: LangGraph durable orchestration, resumable',
  'Flash：原版 DAG，低延迟轻量': 'Flash: native DAG, low latency and lightweight',
  子任务: 'Subtasks',
  任务: 'Task',
  节点: 'Node',
  负责人: 'Owner',
  进度: 'Progress',
  耗时: 'Duration',
  开始时间: 'Started',
  结束时间: 'Finished',
  错误信息: 'Error',
  产物: 'Artifacts',
  取消任务: 'Cancel task',
  重新执行: 'Re-run',
  重新验证: 'Re-verify',
  // ── 知识库/技能 ────────────────────────────────────────
  知识条目: 'Knowledge entries',
  添加知识: 'Add knowledge',
  检索: 'Retrieve',
  技能: 'Skill',
  触发词: 'Trigger words',
  已启用: 'Enabled',
  // ── 消息 ───────────────────────────────────────────────
  会话: 'Session',
  消息: 'Message',
  发送方: 'Sender',
  接收方: 'Receiver',
  内容: 'Content',
  // ── 用户/设置 ──────────────────────────────────────────
  用户名: 'Username',
  昵称: 'Nickname',
  角色: 'Role',
  注册时间: 'Registered at',
  管理员: 'Admin',
  普通用户: 'User',
  我: 'me',
  邮箱: 'Email',
  通知邮箱: 'Notification email',
  邮件通知: 'Email notification',
  // ── 页面通用块 ─────────────────────────────────────────
  概览: 'Overview',
  配置: 'Configuration',
  历史记录: 'History',
  详情信息: 'Details',
  基本信息: 'Basic information',

  // ── 页面标题与导语 ─────────────────────────────────────
  'Agent Registry · 注册与心跳': 'Agent Registry · registration & heartbeat',
  '为每个智能体登记能力画像，让凿刻、测验、审阅与著述各司其职。':
    'Register capability profiles so sculpting, testing, reviewing and writing each play their part.',
  'Project Space · 代码与产物的容器': 'Project Space · a container for code and artifacts',
  '上传源码、浏览产物；每一座庭院，都是意图落地之处。':
    'Upload source and browse artifacts: every courtyard is where intent lands.',
  'Intent Submission · 自然语言驱动': 'Intent Submission · natural language driven',
  '如向神谕陈情：一句话描述所求，系统解析为结构化五元组。':
    'State your wish in one sentence; the system parses it into a structured five-tuple.',
  'Task Orchestration · DAG 编排': 'Task Orchestration · DAG scheduling',
  '解析依赖、拓扑分层，令多智能体如阵列般有序推进。':
    'Resolve dependencies and layer the topology so agents advance in ordered ranks.',
  'Execution Monitor · 实时执行': 'Execution Monitor · live execution',
  '分层推进、实时日志与自愈重试，进程尽在掌握。':
    'Layered progress, live logs and self-healing retries keep every run in sight.',
  'Knowledge Base · 四层知识体系': 'Knowledge Base · four-layer knowledge system',
  'RAG 负责找依据 · LLMWiki 整理知识 · Ontology 对齐业务 · Neo4j 连关系，像丰饶角般持续沉淀软件交付经验。':
    'RAG finds evidence, LLMWiki curates knowledge, Ontology aligns business, Neo4j links relations; experience accumulates over time.',
  'Message Log · 智能体通信': 'Message Log · agent communication',
  '记录智能体之间的每一次通信路径与内容，如信使般传递意图与结果。':
    'Every path and payload between agents, carrying intents and results like a messenger.',
  'Skill Library · 能力沉淀': 'Skill Library · accumulated capability',
  '以 SKILL.md 沉淀可复用的技艺，令智能体代代精进。':
    'Capture reusable craft in SKILL.md so agents improve from generation to generation.',
  '以下是各种场景下的意图描述示例，展示系统如何解析自然语言输入并生成任务规划。 您可以直接复制示例输入到"意图提交"页面进行测试。':
    'Intent descriptions for typical scenarios show how natural language is parsed into a task plan. Copy any example into "Submit intent" to try it.',

  // ── 智能体 / 项目 / IDE ─────────────────────────────────
  一键激活: 'Activate all',
  未上报: 'Never reported',
  加载项目列表失败: 'Failed to load project list',
  注册智能体: 'Register agent',
  模型: 'Model',
  最近心跳: 'Last heartbeat',
  上传项目: 'Upload project',
  选择文件夹: 'Choose folder',
  '选择整个项目文件夹，递归包含所有子目录':
    'Pick a project folder; all subfolders are included recursively',
  上传压缩包: 'Upload archive',
  '选择 .zip 压缩包，自动解压并保留目录结构':
    'Pick a .zip archive; it is extracted with the directory structure preserved',
  '超过 20MB 自动分片上传，中断后重选同一文件可续传':
    'Files over 20MB upload in chunks automatically; re-select the same file to resume an interrupted upload',
  项目名称: 'Project name',
  文件数: 'Files',
  大小: 'Size',
  上传时间: 'Uploaded at',
  搜索并选择项目: 'Search and select a project',
  请先选择项目: 'Select a project first',
  执行: 'Run',
  续跑: 'Resume',
  选择项目后点击文件树中的文件查看内容:
    'After selecting a project, click a file in the tree to view its content',
  '选择项目后，点击文件树中的文件查看内容':
    'After selecting a project, click a file in the tree to view its content',

  // ── 意图 / 任务 / 执行 ─────────────────────────────────
  提交开发意图: 'Submit development intent',
  '技能调用：': 'Skill invocation:',
  '点击标签即写入需求（紫色为已选中）；不写触发词时只注入该角色的核心技能。':
    'Click a tag to append it to the requirement (purple = selected); without trigger words only the role core skill is injected.',
  '选择关联项目（可选）': 'Link a project (optional)',
  创建新项目: 'Create new project',
  '不选项目也可以提交：执行完成后会自动建一个项目存放生成的文件':
    'You can submit without a project: one is created automatically to hold generated files.',
  'Ctrl + Enter 提交': 'Ctrl + Enter to submit',
  用户输入: 'User input',
  关联项目: 'Linked project',
  子任务数: 'Subtasks',
  提交时间: 'Submitted at',
  未关联: 'Not linked',
  代码生成: 'Code generation',
  任务ID: 'Task ID',
  实时推送: 'Live updates',
  '暂无任务，请先在意图页面提交意图并创建任务':
    'No tasks yet; submit an intent and create a task first',
  任务列表: 'Task list',
  执行日志: 'Execution log',
  '等待任务执行...': 'Waiting for a task...',

  // ── 知识库 / 消息 / 技能 ───────────────────────────────
  '证据文档数 (RAG)': 'Evidence documents (RAG)',
  '知识条目 (LLMWiki)': 'Knowledge entries (LLMWiki)',
  '业务概念 (Ontology)': 'Business concepts (Ontology)',
  '证据检索 (RAG) · 找依据': 'Evidence search (RAG) · find grounds',
  '知识库 (LLMWiki) · 整理知识': 'Knowledge (LLMWiki) · curate',
  '业务本体 (Ontology) · 对齐业务': 'Ontology · align business',
  事实知识查询: 'Factual knowledge query',
  语义检索: 'Semantic search',
  清空: 'Clear',
  过滤: 'Filter',
  通信路径: 'Communication path',
  技能配置管理: 'Skill configuration',
  '上传 SKILL.md': 'Upload SKILL.md',
  新建技能: 'New skill',
  技能名称: 'Skill name',
  '标识符 / 触发词': 'Identifier / trigger words',

  // ── 健康检查 ──────────────────────────────────────────
  系统健康检查: 'System health',
  后端服务: 'Backend service',
  数据库连接: 'Database',
  'Redis 连接': 'Redis',
  'API 响应时间': 'API latency',
  执行并发闸门: 'Execution concurrency gate',
  无排队: 'No queue',
  执行中任务: 'Running tasks',
  执行中子任务: 'Running subtasks',
  并发峰值: 'Concurrency peak',
  '累计放行 / 排队超时': 'Released / queue timeouts',
  服务状态详情: 'Service details',
  'API 状态': 'API status',
  数据库状态: 'Database status',
  'Redis 状态': 'Redis status',
  'API 响应延迟': 'API response latency',
  'API 地址': 'API address',
  'Swagger 文档': 'Swagger docs',
  检查历史: 'Check history',
  后端服务端点一览: 'Backend endpoints',
  智能体列表: 'Agent list',
  启动任务执行: 'Start task execution',
  系统配置: 'System config',
  知识库统计: 'Knowledge stats',
  'WebSocket 实时推送': 'WebSocket live push',

  // ── API 文档 ──────────────────────────────────────────
  'API 接口文档': 'API reference',
  接口列表: 'Endpoint list',
  '新窗口打开 Swagger': 'Open Swagger in a new window',
  数据模型一览: 'Data models',
  'OpenAPI JSON': 'OpenAPI JSON',

  // ── 计数与行内片段 ─────────────────────────────────────
  个项目: 'projects',
  // 项目状态标签（Projects 页 STATUS_META）
  生成中: 'Generating',
  半成品: 'Partial',
  就绪: 'Ready',
  未全验: 'Unverified',
  验证未通过: 'Verification failed',
  '·未全验': '· Unverified',
  '置信度:': 'Confidence:',
  '共 ': 'Total ',
  共: 'Total',
  条消息: 'messages',
  条意图: 'intents',
  '浏览证据 (': 'Browse evidence (',
  '知识库 (LLMWiki) · 整理知识 (': 'Knowledge (LLMWiki) · curate (',
  '业务本体 (Ontology) · 对齐业务 (': 'Ontology · align business (',
  字符: 'characters',
  '任务:': 'Task:',
  '产出字段:': 'Output fields:',
  '索引时间:': 'Indexed at:',
  '智能体类型:': 'Agent type:',
  '数据持久化路径：': 'Storage path:',

  // ── 安全验证 ──────────────────────────────────────────
  安全验证: 'Security check',
  答案: 'Answer',
  换一题: 'Refresh',
  验证码答案: 'CAPTCHA answer',
  请先填写验证码: 'Enter the CAPTCHA first',
  '连续登录失败，请输入验证码后重试': 'Too many failed logins. Enter the CAPTCHA to continue',
  运维管理员: 'Ops admin',
  业务管理员: 'Business admin',

  // ── 示例页（Examples）· 页面 UI ────────────────────────
  浏览示例: 'Browse examples',
  快速上手: 'Quick start',
  复制示例输入: 'Copy example input',
  复制输入: 'Copy input',
  场景说明: 'Scenario',
  适用场景: 'When to use',
  使用技巧: 'Tips',
  查看解析结果: 'View parsed output',
  '子任务 ×': 'Subtasks ×',
  '(置信度': '(Confidence',
  '术语解释：': 'Terms:',
  '非功能约束：': 'Non-functional constraints:',
  '领域：': 'Domain:',
  目标描述: 'Target description',
  技术约束: 'Tech constraints',
  语义上下文: 'Semantic context',
  需求列表: 'Requirements',
  '子任务拆分（共': 'Subtasks (',
  '个）': 'in total)',
  '前置:': 'Depends:',
  '搜索示例...（输入关键词、技术栈或场景）': 'Search examples... (keyword, tech stack or scenario)',
  个示例: 'examples',
  '未找到匹配的示例，请尝试其他关键词': 'No matching examples. Try other keywords.',

  // ── 示例页 · 快速上手 ─────────────────────────────────
  '如何使用 IACP 平台？': 'How do I use the IACP platform?',
  '第 1 步：输入意图': 'Step 1: Describe your intent',
  '第 2 步：查看解析结果': 'Step 2: Review the parsed result',
  '第 3 步：执行与监控': 'Step 3: Execute and monitor',
  '第 4 步：查看结果': 'Step 4: View the results',
  意图类型说明: 'Intent types explained',
  智能体类型说明: 'Agent types explained',
  '用自然语言描述您想要的软件开发任务。比如':
    'Describe the software task you want in natural language. For example',
  '"帮我用 FastAPI 写一个用户管理模块"': '"Build a user management module with FastAPI"',
  '。 系统会自动理解您的需求，解析为结构化的任务规划。':
    '. The system understands your need and parses it into a structured task plan.',
  '一个好的意图描述应该包含：': 'A good intent description includes:',
  做什么: 'what to build',
  用什么技术栈: 'which tech stack to use',
  有什么约束: 'which constraints apply',
  '系统解析后，您可以在意图页面查看：意图类型、目标描述、子任务拆分、语义上下文（术语解释和非功能约束）。 确认无误后点击':
    'After parsing, the intent page shows the intent type, target description, subtask breakdown and semantic context (terms and non-functional constraints). Once verified, click',
  '"创建任务"': '"Create task"',
  在: 'On the',
  页面点击: 'page, click',
  '"执行"': '"Execute"',
  '按钮启动任务。左侧查看任务列表和子任务状态，右侧"执行日志"面板实时显示执行进度。 在':
    'to start the task. The left side lists tasks and subtask status, while the right "Execution log" panel shows live progress. On the',
  '页面可查看 DAG 可视化图。': 'page, you can view the DAG visualization.',
  '执行完成后，在': 'When execution finishes, on the',
  '页面点击"DAG"按钮查看子任务输出代码。 在':
    'page, click the "DAG" button to view subtask output code. On the',
  '页面查看智能体之间的通信记录。 产物会自动索引到':
    'page, view the communication records between agents. Artifacts are indexed into the',
  '供后续检索。': 'for later retrieval.',

  // ── 示例页 · 意图/智能体类型说明 ──────────────────────
  代码审查: 'Code review',
  测试生成: 'Test generation',
  文档生成: 'Doc generation',
  全流程: 'Full cycle',
  '生成可运行的业务代码，支持多种语言和框架':
    'Generates runnable business code across languages and frameworks',
  '对代码进行安全、性能和最佳实践审查': 'Reviews code for security, performance and best practices',
  '生成单元测试代码，确保覆盖率和质量': 'Generates unit tests to ensure coverage and quality',
  '基于代码自动生成 API 和技术文档': 'Auto-generates API and technical docs from code',
  '编码→测试→审查→文档一站式完成': 'One-stop coding → testing → review → documentation',
  代码智能体: 'Code agent',
  测试智能体: 'Test agent',
  审查智能体: 'Review agent',
  文档智能体: 'Doc agent',

  // ── 示例页 · 示例 1 代码生成 ──────────────────────────
  'Web 后端 API': 'Web backend API',
  '帮我用 FastAPI 写一个用户管理模块，包含注册、登录、获取个人信息接口，用 JWT 做身份认证，数据存 PostgreSQL。':
    'Write a user management module with FastAPI, including register, login and profile endpoints; use JWT for authentication and PostgreSQL for storage.',
  '适用于需要从零生成业务代码的场景。您可以指定技术栈、框架和数据库，系统会自动拆分子任务并分发到对应智能体执行。':
    'For generating business code from scratch. Specify the stack, framework and database; the system splits subtasks and dispatches them to the right agents.',
  '新建模块、CRUD 接口、数据模型、认证鉴权等后端开发任务':
    'Backend tasks such as new modules, CRUD APIs, data models and authentication',
  '明确指定框架（如 FastAPI / Flask / Spring Boot）可获得更精准的代码':
    'Specify the framework (e.g. FastAPI / Flask / Spring Boot) for more precise code',
  '务必说明数据存储方式（PostgreSQL / MySQL / SQLite）':
    'Always state the storage engine (PostgreSQL / MySQL / SQLite)',
  '如有特殊约束（安全合规、性能要求）一并提出':
    'Mention special constraints (security compliance, performance) up front',
  '基于 FastAPI 的用户管理模块，含注册/登录/个人信息接口，JWT 认证，PostgreSQL 存储':
    'FastAPI user management module with register/login/profile endpoints, JWT auth and PostgreSQL storage',
  'POST /register — 用户注册，密码 bcrypt 哈希':
    'POST /register — user registration with bcrypt password hashing',
  'POST /login — 用户登录，返回 JWT access_token':
    'POST /login — user login, returns a JWT access_token',
  'GET /me — 获取当前登录用户个人信息': 'GET /me — get the current user profile',
  'JWT Bearer Token 认证中间件': 'JWT Bearer Token auth middleware',
  '定义 User 数据模型 (SQLAlchemy ORM) 及数据库迁移':
    'Define the User data model (SQLAlchemy ORM) and DB migration',
  '实现 /register 注册接口，含参数校验和密码哈希':
    'Implement /register with validation and password hashing',
  '实现 /login 登录接口，生成并返回 JWT Token':
    'Implement /login that issues and returns a JWT Token',
  '实现 JWT 认证依赖注入及 /me 个人信息接口':
    'Implement JWT auth dependency injection and the /me profile endpoint',
  '为注册、登录、个人信息接口编写 pytest 单元测试':
    'Write pytest unit tests for register, login and profile endpoints',
  'JSON Web Token 无状态身份认证': 'JSON Web Token, stateless authentication',
  '密码哈希算法，防止明文存储': 'Password hashing algorithm; prevents plaintext storage',
  'Create/Read/Update/Delete 标准数据操作': 'Standard Create/Read/Update/Delete data operations',
  '密码长度至少 8 位，含大小写字母和数字':
    'Password at least 8 chars with upper/lowercase letters and digits',
  'JWT 过期时间 30 分钟': 'JWT expires in 30 minutes',
  '接口响应时间 < 200ms': 'API response time < 200ms',

  // ── 示例页 · 示例 2 代码审查 ──────────────────────────
  安全与性能审查: 'Security & performance review',
  '审查 src/services/order_service.py 的代码，关注 SQL 注入风险、事务处理是否正确，以及是否有性能问题。':
    'Review src/services/order_service.py, focusing on SQL injection risks, transaction correctness and performance issues.',
  '适用于对已有代码进行质量把关。系统会从安全漏洞、事务正确性和性能瓶颈三个维度进行审查，输出分级报告。':
    'For quality control of existing code. Reviews security vulnerabilities, transaction correctness and performance bottlenecks, and outputs a graded report.',
  '代码质量检查、安全审计、性能分析、上线前 Review':
    'Code quality checks, security audits, performance analysis and pre-release review',
  指定具体文件路径能让审查更聚焦: 'A concrete file path keeps the review focused',
  '可附上关注点（SQL 注入 / XSS / 并发 / 内存泄漏等）':
    'Attach focus points (SQL injection / XSS / concurrency / memory leaks, etc.)',
  '审查报告按 Critical/High/Medium/Low 分级': 'The report is graded Critical/High/Medium/Low',
  '对 src/services/order_service.py 进行安全、事务和性能审查':
    'Security, transaction and performance review of src/services/order_service.py',
  '检查是否存在 SQL 注入风险，特别是拼接 SQL 的地方':
    'Check for SQL injection risks, especially string-concatenated SQL',
  '验证数据库事务边界是否正确（commit/rollback）':
    'Verify transaction boundaries (commit/rollback) are correct',
  '识别 N+1 查询等性能问题': 'Spot performance issues such as N+1 queries',
  输出结构化审查报告: 'Output a structured review report',
  '扫描 SQL 注入风险点（字符串拼接、未参数化查询）':
    'Scan for SQL injection risks (string concatenation, non-parameterized queries)',
  '审查事务处理逻辑：边界是否正确，异常时是否回滚':
    'Review transaction logic: correct boundaries and rollback on errors',
  '分析 ORM 查询模式，检测 N+1 问题及索引缺失':
    'Analyze ORM query patterns; detect N+1 issues and missing indexes',
  'SQL 注入': 'SQL injection',
  '攻击者通过输入恶意 SQL 片段篡改数据库查询':
    'Attackers tamper with DB queries by injecting malicious SQL fragments',
  'N+1 查询': 'N+1 query',
  'ORM 中循环内逐条查询导致的性能反模式':
    'An anti-pattern where per-row queries inside loops hurt performance',
  事务边界: 'Transaction boundary',
  '数据库操作的原子性范围，确保数据一致性':
    'Atomic scope of DB operations that guarantees consistency',
  所有数据库查询必须使用参数化: 'All database queries must be parameterized',
  事务失败时必须完整回滚: 'Transactions must roll back fully on failure',
  '审查结果按严重程度分级（Critical/High/Medium/Low）':
    'Findings graded by severity (Critical/High/Medium/Low)',
  可按模块分组组织文档结构: 'Docs can be organized by module',

  // ── 示例页 · 示例 3 测试生成 ──────────────────────────
  单元测试覆盖: 'Unit test coverage',
  '给 utils/validators.py 里的所有校验函数写单元测试，覆盖率要达到 90%，包含边界值和异常输入。':
    'Write unit tests for every validator in utils/validators.py with 90% coverage, including boundary values and invalid inputs.',
  '适用于为现有代码补充测试。系统会先分析可测试函数，再生成正常值、边界值和异常输入三类用例，最后验证覆盖率是否达标。':
    'For adding tests to existing code. The system analyzes testable functions, generates normal/boundary/invalid input cases, then verifies coverage.',
  '补充单测、提升覆盖率、回归测试、接口测试':
    'Adding unit tests, raising coverage, regression and API testing',
  指定目标文件或模块路径: 'Specify the target file or module path',
  '设定覆盖率目标（建议 ≥ 85%）': 'Set a coverage target (85%+ recommended)',
  '明确测试框架（pytest / Jest / JUnit）': 'State the test framework (pytest / Jest / JUnit)',
  可要求包含边界值和异常输入用例: 'Ask for boundary and invalid-input cases',
  '为 utils/validators.py 编写全面单元测试，覆盖率 ≥90%':
    'Comprehensive unit tests for utils/validators.py with ≥90% coverage',
  覆盖所有公开校验函数: 'Cover all public validator functions',
  '包含正常输入、边界值、异常输入三类用例': 'Include normal, boundary and invalid input cases',
  '使用 pytest 框架': 'Use the pytest framework',
  '行覆盖率 ≥ 90%': 'Line coverage ≥ 90%',
  '分析 utils/validators.py 提取所有可测试函数签名':
    'Analyze utils/validators.py and extract testable function signatures',
  编写正常输入测试用例: 'Write normal-input test cases',
  '编写边界值测试用例（空字符串、None、极大值等）':
    'Write boundary test cases (empty strings, None, huge values, etc.)',
  '编写异常输入测试用例（类型错误、格式错误等）':
    'Write invalid-input test cases (type errors, format errors, etc.)',
  '运行覆盖率检查，验证 ≥90%，输出缺失行报告':
    'Run coverage checks, verify ≥90% and report missing lines',
  边界值测试: 'Boundary value testing',
  针对输入有效范围边界及边界外值设计测试用例:
    'Design cases at and beyond the edges of valid input ranges',
  覆盖率: 'Coverage',
  测试代码执行时覆盖被测试代码行数的比例:
    'The share of tested code lines executed by the test suite',
  'pytest 中用于准备测试环境和数据的装饰器':
    'A pytest decorator for preparing test environments and data',
  '每函数至少 3 类测试用例': 'At least 3 case types per function',
  '使用 parametrize 减少重复': 'Use parametrize to reduce duplication',
  '覆盖率使用 pytest-cov 测量': 'Coverage measured with pytest-cov',

  // ── 示例页 · 示例 4 文档生成 ──────────────────────────
  'API 文档自动化': 'API docs automation',
  '为整个项目生成 API 文档，基于代码中的 docstring 和 FastAPI 路由定义，输出 Markdown 格式。':
    'Generate API docs for the whole project from docstrings and FastAPI route definitions, output as Markdown.',
  '适用于为项目快速生成或更新技术文档。系统会扫描路由、提取 docstring，生成包含参数说明和使用示例的结构化文档。':
    'For quickly generating or updating technical docs. The system scans routes, extracts docstrings and builds structured docs with parameter details and examples.',
  'API 文档、README、接口说明、部署文档': 'API docs, READMEs, endpoint guides and deployment docs',
  '代码中写好 docstring 能大幅提升文档质量': 'Good docstrings in code greatly improve doc quality',
  '指定输出格式（Markdown / OpenAPI / HTML）':
    'Specify the output format (Markdown / OpenAPI / HTML)',
  '基于代码 docstring 和路由定义生成项目 API 文档':
    'Generate project API docs from docstrings and route definitions',
  '扫描所有 FastAPI 路由端点': 'Scan all FastAPI route endpoints',
  '提取 docstring 中的参数说明、返回值说明':
    'Extract parameter and return-value descriptions from docstrings',
  '生成 Markdown 格式文档，含请求/响应示例':
    'Generate Markdown docs with request/response examples',
  '扫描项目路由文件，收集所有 API 端点元信息':
    'Scan route files and collect metadata for all API endpoints',
  '提取各端点 docstring 并生成参数/返回值说明':
    'Extract endpoint docstrings into parameter/return descriptions',
  '按模块生成结构化 Markdown 文档': 'Generate structured Markdown docs per module',
  '审查文档完整性，确保所有端点都有文档覆盖':
    'Review doc completeness; every endpoint must be documented',
  'Python 函数/类/模块的文档字符串，用于描述用途和用法':
    'Docstrings describing the purpose and usage of Python functions/classes/modules',
  'RESTful API 标准描述规范，FastAPI 自动生成':
    'The standard RESTful API description spec, generated automatically by FastAPI',
  '轻量级标记语言，用于格式化文档': 'A lightweight markup language for formatting documents',
  '文档需包含请求参数、请求体、响应模型说明':
    'Docs must cover request params, request bodies and response models',
  '每个端点需附带 curl 示例': 'Every endpoint ships with a curl example',
  '文档按 REST 资源分组': 'Docs grouped by REST resource',

  // ── 示例页 · 示例 5 全流程开发 ────────────────────────
  全流程开发: 'Full-cycle development',
  从零实现完整功能: 'Build a complete feature from scratch',
  '我要做一个 Todo 列表应用的后端，用 Flask + SQLite，需要增删改查 todo 项、标记完成/未完成，写完代码后要做测试和代码审查。':
    'Build the backend of a Todo list app with Flask + SQLite: CRUD for todo items, mark done/undone, then test and review the code.',
  '适用于端到端的完整开发任务。系统会依次执行编码、测试、审查、文档生成，覆盖软件开发生命周期的全过程。':
    'For end-to-end development tasks. The system runs coding, testing, review and documentation in sequence across the whole delivery lifecycle.',
  '新项目从零搭建、完整模块开发、一站式交付':
    'Greenfield setups, full module development and one-stop delivery',
  描述完整的业务需求和验收标准: 'Describe complete requirements and acceptance criteria',
  '系统会自动分配编码→测试→审查→文档四个阶段':
    'The system stages coding → testing → review → documentation automatically',
  适合一次交付可直接上线的代码: 'Ideal for production-ready code in one delivery',
  'Flask + SQLite 的 Todo 列表后端全流程开发（编码→测试→审查）':
    'Full-cycle Flask + SQLite Todo backend (coding → testing → review)',
  'CRUD 操作：新建、查看列表、查看详情、更新、删除':
    'CRUD: create, list, view detail, update and delete',
  '标记 Todo 项为已完成/未完成': 'Mark todo items done/undone',
  '数据持久化到 SQLite': 'Persist data to SQLite',
  'pytest 测试覆盖所有 API': 'pytest tests covering every API',
  代码审查确保质量: 'Code review to ensure quality',
  '定义 Todo 数据模型及 SQLite 初始化': 'Define the Todo data model and initialize SQLite',
  '实现 CRUD API 路由': 'Implement CRUD API routes',
  '实现标记完成/未完成的 PATCH 端点': 'Implement the PATCH endpoint for done/undone marking',
  '编写 API 集成测试覆盖所有端点': 'Write API integration tests covering all endpoints',
  '审查代码：路由设计、错误处理、SQL 安全性': 'Review routes, error handling and SQL safety',
  '生成 API 使用说明文档': 'Generate API usage documentation',
  'Flask 中组织路由的模块化方式': 'The modular way to organize routes in Flask',
  集成测试: 'Integration test',
  '测试完整 API 请求-响应流程，不 mock 数据库':
    'Tests the full API request-response flow without mocking the database',
  '遵循 Flask 最佳实践': 'Follow Flask best practices',
  '使用 Flask-SQLAlchemy 简化 ORM': 'Use Flask-SQLAlchemy to simplify the ORM',
  '错误返回统一 JSON 格式': 'Errors return a unified JSON format',
  '测试覆盖率 ≥ 85%': 'Test coverage ≥ 85%',

  // ── 示例页 · 示例 6 基础设施编排 ──────────────────────
  基础设施编排: 'Infrastructure orchestration',
  'Docker Compose 微服务部署': 'Docker Compose microservice deployment',
  '帮我用 Docker Compose 编排一个微服务环境，包含 FastAPI 应用 + PostgreSQL + Redis，并写健康检查端点。':
    'Orchestrate a microservice environment with Docker Compose: FastAPI app + PostgreSQL + Redis, plus a health check endpoint.',
  '适用于 DevOps 和基础设施场景。系统会生成 Dockerfile、compose 配置和健康检查代码，支持容器化部署。':
    'For DevOps and infrastructure scenarios. The system generates the Dockerfile, compose config and health-check code for containerized deployment.',
  '容器化部署、微服务编排、基础设施即代码、CI/CD 配置':
    'Containerized deployment, microservice orchestration, IaC and CI/CD config',
  列出所有需要的服务组件: 'List every required service component',
  说明服务间依赖关系: 'Describe dependencies between services',
  可要求编写部署文档和启动脚本: 'Ask for deployment docs and startup scripts',
  'Docker Compose 编排微服务环境：FastAPI + PostgreSQL + Redis，含健康检查':
    'Docker Compose microservice environment: FastAPI + PostgreSQL + Redis with health checks',
  'Dockerfile 构建 FastAPI 应用镜像': 'Dockerfile builds the FastAPI app image',
  'docker-compose.yml 编排三服务': 'docker-compose.yml orchestrates the three services',
  'FastAPI 健康检查端点 /health': 'FastAPI health check endpoint /health',
  'PostgreSQL 和 Redis 连接配置': 'PostgreSQL and Redis connection config',
  '编写 FastAPI Dockerfile（多阶段构建）': 'Write the FastAPI Dockerfile (multi-stage build)',
  '编写 docker-compose.yml 定义三个服务及网络':
    'Write docker-compose.yml defining the three services and networks',
  '实现 /health 健康检查端点（检查 DB 和 Redis 连通性）':
    'Implement the /health endpoint (checks DB and Redis connectivity)',
  编写部署说明文档: 'Write deployment documentation',
  '多容器 Docker 应用编排工具': 'An orchestrator for multi-container Docker applications',
  多阶段构建: 'Multi-stage build',
  'Docker 镜像构建优化策略，减小最终镜像体积':
    'A Docker build optimization that shrinks the final image',
  '服务间通信使用 Docker 内部网络': 'Services communicate over the Docker internal network',
  'PostgreSQL 数据持久化使用 volume': 'Persist PostgreSQL data with a volume',
  '/health 端点需返回各依赖状态': 'The /health endpoint must report each dependency status',

  // ── 示例页 · 示例 7 数据处理 ──────────────────────────
  数据处理: 'Data processing',
  'ETL 数据管道': 'ETL data pipeline',
  '写一个 ETL 脚本，从 CSV 文件读取销售数据，清洗后写入 MySQL，用 pandas 处理，并生成数据质量报告。':
    'Write an ETL script that reads sales data from CSV, cleans it with pandas, loads it into MySQL and produces a data quality report.',
  '适用于数据工程场景。系统会生成完整的 ETL 管道代码，包含数据清洗、数据库写入和质量监控。':
    'For data engineering. The system generates a complete ETL pipeline with cleansing, database loading and quality monitoring.',
  '数据迁移、数据清洗、报表生成、数据管道搭建':
    'Data migration, cleansing, report generation and pipeline building',
  说明数据源格式和目标存储: 'Describe the source format and target storage',
  '指定数据清洗规则（去重、缺失值处理等）': 'Specify cleansing rules (dedup, missing values, etc.)',
  可要求生成数据质量报告: 'Ask for a data quality report',
  '基于 pandas 的 ETL 脚本：CSV→清洗→MySQL，含数据质量报告':
    'pandas ETL script: CSV → cleanse → MySQL, with a data quality report',
  '从 CSV 读取销售数据': 'Read sales data from CSV',
  '数据清洗：去重、缺失值处理、类型转换': 'Cleanse data: dedup, missing values and type casting',
  '写入 MySQL 目标表': 'Load into the target MySQL table',
  '生成数据质量报告（行数、缺失率、异常值）':
    'Generate a data quality report (row counts, missing rate, outliers)',
  '实现 CSV 读取和 DataFrame 构建逻辑': 'Implement CSV reading and DataFrame construction',
  '实现数据清洗：去重、fillna、dtype 转换': 'Implement cleansing: dedup, fillna and dtype casting',
  '实现 MySQL 写入 (SQLAlchemy + to_sql)': 'Implement MySQL loading (SQLAlchemy + to_sql)',
  '生成数据质量报告（控制台 + 日志文件输出）':
    'Generate the data quality report (console + log file)',
  '验证 ETL 流程端到端正确性': 'Verify the ETL flow end to end',
  'Extract/Transform/Load 数据抽取-转换-加载流程': 'The Extract/Transform/Load pipeline',
  'pandas 核心二维数据结构': 'The core 2-D data structure in pandas',
  'pandas 写入数据库的方法': 'The pandas method for writing to databases',
  '支持增量写入（append 模式）': 'Support incremental writes (append mode)',
  '缺失率 > 30% 的列需告警': 'Alert on columns with >30% missing values',
  '异常值使用 IQR 方法检测': 'Detect outliers with the IQR method',

  // ── 示例页 · 示例 8 智能推断 ──────────────────────────
  智能推断: 'Smart inference',
  '简短/模糊输入': 'Short/vague input',
  帮我写个登录: 'Write me a login',
  '即使您只给出简短描述，系统也能根据上下文推断意图并生成合理的任务规划。但置信度较低，建议补充更多细节以获得更精确的结果。':
    'Even from a short description the system infers the intent and drafts a reasonable plan. Confidence is lower; add details for more precise results.',
  '快速原型、场景探索、低门槛试用':
    'Quick prototypes, scenario exploration and low-friction trials',
  简短输入会得到较低置信度的推断: 'Short inputs yield lower-confidence inference',
  建议至少指定技术栈和框架: 'Specify at least the stack and framework',
  '可以逐步补充细节，系统会迭代优化':
    'Add details step by step; the system refines the plan iteratively',
  实现用户登录功能: 'Implement user login',
  用户凭据验证接口: 'Credential verification endpoint',
  登录成功后返回身份令牌: 'Return an identity token after successful login',
  '实现登录接口：验证用户名密码，返回 Token':
    'Implement login: verify username/password and return a token',
  需要用户进一步澄清技术栈和认证方式: 'The user should clarify the stack and auth method',

  // ── 页面补充（英文模式遗漏文案） ──────────────────────
  '， 索引子任务执行产物为向量证据，提供语义检索，为上层整理与对齐提供原始依据。':
    ', indexes subtask artifacts as vector evidence to enable semantic retrieval and provide raw material for higher-level organization and alignment.',
  '... 内容已截断 (共': '... content truncated (total',
  '），把知识对齐到业务语义。': '), aligning knowledge to business semantics.',
  '）失败：': ') failed: ',
  '[编辑失败]': '[Edit failed]',
  '[删除失败]': '[Delete failed]',
  '[注册失败]': '[Registration failed]',
  '# 技能名称\n\n技能的系统提示词内容，将注入到 LLM 的 system prompt 中...':
    '# Skill name\n\nThe skill system prompt, injected into the LLM system prompt...',
  '| 图:': '| Graph:',
  '阿尔戈号 · 智能体协作平台': 'ARGO · Agent collaboration platform',
  '按 Session ID 过滤...': 'Filter by Session ID...',
  按模块分组组织文档结构: 'Organize the doc structure by module',
  '按钮启动任务。 左侧查看任务列表和子任务状态，右侧"执行日志"面板实时显示执行进度。 在':
    'to start the task. The left side lists tasks and subtask status, while the right "Execution log" panel shows live progress. On the',
  '保存 (Ctrl+S)': 'Save (Ctrl+S)',
  保存成功: 'Saved',
  保存失败: 'Save failed',
  编号: 'No.',
  编辑技能配置: 'Edit skill config',
  '编辑失败，请检查后端服务': 'Edit failed, check that the backend is running',
  编辑智能体: 'Edit Agent',
  编排器: 'Orchestrator',
  '编排任务已执行完毕，可前往执行监控查看产物。':
    'The orchestration task has finished; view the artifacts in Execution monitor.',
  '编译通过，但未完成完整验证': 'Compiles, but full verification is incomplete',
  '验证未通过：文件都在，但编译或测试没过':
    'Verification failed: all files are present but the compile or test check did not pass',
  标识符: 'Identifier',
  操作失败: 'Action failed',
  '操作失败，请稍后重试': 'Action failed, please try again later',
  查看: 'View',
  查询: 'Query',
  '产物状态：': 'Artifact status: ',
  '抽取并维护业务概念、术语与层级关系（存入':
    'Extracts and maintains business concepts, terms and hierarchies (stored in',
  创建任务: 'Create task',
  创建任务并执行: 'Create and run task',
  '从失败节点续跑？': 'Resume from the failed node?',
  '打开身份验证器 App，输入当前 6 位动态码':
    'Open your authenticator app and enter the current 6-digit code',
  '代码都生成了，但沙箱编译或测试验证失败，见下方错误':
    'Code was generated, but the sandbox compile or test check failed; see the errors below',
  当前没有未保存内容: 'No unsaved changes',
  当前密码: 'Current password',
  '当前文件编译通过，但项目仍不完整（有节点没跑完）':
    'The current file compiles, but the project is still incomplete (some nodes did not finish)',
  '当前文件编译无错误，但验证有缺口（未做类型/启动检查），结论不完整':
    'The current file has no compile errors, but verification has gaps (no type or startup check), so the conclusion is incomplete',
  '当前文件有未保存修改，请先保存后再切换':
    'The current file has unsaved changes; save before switching',
  '当前文件有未保存修改，请先保存后再切换项目':
    'The current file has unsaved changes; save before switching projects',
  '当前状态：': 'Current status: ',
  当前状态无法取消: 'Cannot cancel in the current state',
  登录成功: 'Signed in',
  '登录后健康明细（DB/Redis/存储/并发）':
    'Health details after sign-in (DB/Redis/storage/concurrency)',
  '登录状态已失效，无法建立实时连接': 'Session expired, cannot open the real-time connection',
  调用技能: 'Invoke skill',
  定义: 'Definition',
  丢弃: 'Discard',
  动态验证码: 'Authenticator code',
  读取两步验证状态失败: 'Failed to read 2FA status',
  读取文件失败: 'Failed to read file',
  端点地址: 'Endpoint URL',
  多节点冲突: 'Multi-node conflict',
  二进制文件不支持在线预览: 'Binary files cannot be previewed online',
  '分片上传已取消，重新选择同一文件可从断点续传':
    'Chunked upload cancelled; reselect the same file to resume from the last chunk',
  '分片上传中，中断后重新选择同一文件可从断点续传':
    'Chunked upload in progress; if interrupted, reselect the same file to resume',
  '父概念:': 'Parent concept:',
  复制触发词: 'Copy trigger words',
  复制密钥: 'Copy key',
  复制内容: 'Copy content',
  '该账号已启用多因子认证，请输入验证器动态码':
    'This account has MFA enabled; enter the authenticator code',
  概念的业务含义: 'Business meaning of the concept',
  概念名称: 'Concept name',
  概念已添加: 'Concept added',
  '个，总计': 'items, total',
  '个节点）': 'nodes)',
  个任务在排队: 'tasks queued',
  '个是历史文件（不是本次任务的产物， 自动修复不会处理）：':
    'are legacy files (not artifacts of this task, so auto-repair skips them):',
  个文件: 'files',
  '公开探活（整体状态 + 图投影三态）':
    'Public liveness (overall status + graph projection tri-state)',
  关闭动态码: 'Disable authenticator code',
  关闭两步验证: 'Disable two-factor authentication',
  '关闭两步验证需输入当前动态码；关闭后登录不再校验第二因子。':
    'Disabling 2FA requires the current authenticator code; sign-in will no longer check a second factor.',
  归档存储: 'Archive storage',
  '后端服务未连接，请先启动后端': 'Backend not connected; start the backend first',
  '后端未返回任务 ID': 'The backend did not return a task ID',
  后端未返回图投影状态: 'The backend did not return the graph projection status',
  恢复: 'Restore',
  回复: 'Reply',
  '会带着编译错误重新生成：': 'Regenerated along with the compile errors:',
  获取业务本体失败: 'Failed to load the ontology',
  获取证据列表失败: 'Failed to load evidence',
  获取知识库统计失败: 'Failed to load knowledge base stats',
  获取知识条目失败: 'Failed to load knowledge entries',
  基于: 'Based on',
  '基于代码 docstring 和路由定义生成项目 API 文档 (Markdown)':
    'Generate project API docs from docstrings and route definitions (Markdown)',
  激活失败: 'Activation failed',
  集群内投影: 'In-cluster projection',
  技能标识符: 'Skill identifier',
  '技能的系统提示词内容，将注入到 LLM 的 system prompt 中...':
    'The skill system prompt, injected into the LLM system prompt...',
  技能功能描述: 'Skill description',
  技能详情: 'Skill details',
  技术栈: 'Tech stack',
  '祭坛之火昼夜不熄，即为城邦安泰之兆——此处监测各服务的心跳与火焰。':
    'The altar fire never dies, a sign of civic health: service heartbeats and flames are watched here.',
  加载项目失败: 'Failed to load projects',
  加载意图列表失败: 'Failed to load intents',
  '监控服务运行状态，自动检测故障端点': 'Monitors service health and detects failing endpoints',
  检测到未提交的草稿: 'Unsaved draft detected',
  检查失败: 'Check failed',
  检索失败: 'Retrieval failed',
  降级: 'Degraded',
  '节点全部完成且没有编译错误，但验证有缺口（如未做类型/启动检查、测试未运行），结论不完整，详见验证结论':
    'All nodes finished with no compile errors, but verification has gaps (for example no type or startup check, or tests did not run), so the conclusion is incomplete; see the verification result',
  结论已过期: 'Conclusion is stale',
  '解析中...': 'Parsing...',
  '就绪探针（依赖不可用时 503）': 'Readiness probe (503 when a dependency is down)',
  开始续跑: 'Start resume',
  可写: 'Writable',
  框架: 'Framework',
  '蜡板与铜笔静候于此——如昔日的缮写室，等待落笔。':
    'Wax tablets and bronze pens wait here, as in a scriptorium of old, for the first stroke.',
  来源节点: 'Source node',
  来源证据: 'Source evidence',
  历史意图: 'Intent history',
  '例如：代码审查': 'e.g. Code review',
  '例如：code_review': 'e.g. code_review',
  '例如：CodeAgent-01': 'e.g. CodeAgent-01',
  两步验证已关闭: 'Two-factor authentication disabled',
  '两步验证已启用，下次登录需要动态码':
    'Two-factor authentication enabled; the next sign-in requires an authenticator code',
  两次输入的新密码不一致: 'The new passwords do not match',
  '留空则不修改,填写新密钥将覆盖旧密钥':
    'Leave blank to keep it; a new secret overwrites the old one',
  '留空则不修改...': 'Leave blank to keep it...',
  '密码已修改，请重新登录': 'Password changed, please sign in again',
  '密钥仅在此时显示一次，关闭后将无法再次查看':
    'The secret is shown only once and cannot be viewed again after closing',
  '密钥仅在注册时返回明文，请立即保存':
    'The secret is returned in plain text only at registration; save it now',
  '描述：': 'Description: ',
  目标: 'Goal',
  能力: 'Capabilities',
  能力描述: 'Capability description',
  能力名称: 'Capability name',
  能力配置: 'Capability config',
  '能力配置（可选）': 'Capability config (optional)',
  配置参数: 'Parameters',
  '配置参数（JSON）': 'Parameters (JSON)',
  其中: 'Of which',
  启动失败: 'Failed to start',
  启动执行: 'Start run',
  启动执行失败: 'Failed to start the run',
  启用动态码: 'Enable authenticator code',
  启用状态: 'Enabled',
  清空失败: 'Failed to clear',
  请求失败: 'Request failed',
  '请输入 6 位动态码': 'Enter the 6-digit code',
  '请输入 API 密钥': 'Enter the API key',
  请输入动态验证码: 'Enter the authenticator code',
  请输入概念名称: 'Enter the concept name',
  请输入技能标识符: 'Enter the skill identifier',
  请输入开发意图: 'Enter your development intent',
  请输入模型名称: 'Enter the model name',
  请输入显示名称: 'Enter a display name',
  请输入新项目名称: 'Enter the new project name',
  请输入智能体类型: 'Enter the Agent type',
  请输入智能体名称: 'Enter the Agent name',
  取消上传: 'Cancel upload',
  取消失败: 'Failed to cancel',
  取消信号已发送: 'Cancel signal sent',
  '全部节点完成，编译与已发现的测试全部通过':
    'All nodes finished and the compile and discovered tests passed',
  权限管理: 'Permissions',
  '确定删除?': 'Delete?',
  '确定删除此项目？文件也将一并删除。': 'Delete this project? Its files will be deleted too.',
  '确定删除此意图？关联的任务和消息也将一并删除。':
    'Delete this intent? Its tasks and messages will be deleted too.',
  '确定删除该知识条目？': 'Delete this knowledge entry?',
  '确定要清空整个证据库吗？': 'Clear the entire evidence store?',
  '确定要取消执行吗？': 'Cancel the run?',
  确认取消: 'Confirm cancel',
  确认上传: 'Confirm upload',
  确认新密码: 'Confirm new password',
  '任务 DAG 可视化': 'Task DAG view',
  '任务创建成功，执行已启动': 'Task created and the run has started',
  '任务失败或取消，已完成节点的代码已保留，可继续修改或续跑':
    'The task failed or was cancelled; code from completed nodes is kept, so you can keep editing or resume',
  '任务已被取消。': 'The task was cancelled.',
  任务已开始执行: 'The task has started',
  任务已取消: 'Task cancelled',
  任务已完成: 'Task completed',
  '任务在子任务阶段失败，可前往执行监控查看错误详情。':
    'The task failed during a subtask; see Execution monitor for error details.',
  '任务正在执行，已完成的节点产物会实时落盘':
    'The task is running; artifacts from completed nodes are written to disk in real time',
  '任务执行结束，最终状态: cancelled': 'Task finished, final status: cancelled',
  任务执行失败: 'Task failed',
  '如：令牌认证, Token Auth': 'e.g. Token auth, Token Auth',
  '如：api_design / web_backend': 'e.g. api_design / web_backend',
  '如：JWT 认证': 'e.g. JWT auth',
  '如忒弥斯手中的天平——权限点与授权，皆衡之于法度。':
    'Like the scales of Themis: permissions and grants are weighed against the law.',
  '如同市民大会上的名册——每一位公民，皆可在此登记、查证与除名。':
    'Like the citizen roll of the assembly: every citizen can be registered, verified and removed here.',
  '如展柜中的红绘陶器，一器一典——各场景的意图示例皆可复制至「意图提交」直接试炼。':
    'Like red-figure pottery in a display case, one piece and one tale: copy any scenario example into Submit intent and try it right away.',
  事实知识查询失败: 'Factual knowledge query failed',
  删除失败: 'Delete failed',
  '删除失败，请确认后端服务已启动': 'Delete failed; check that the backend is running',
  '上传失败：大文件中断后重新选择同一文件可从断点续传':
    'Upload failed: if a large file was interrupted, reselect the same file to resume',
  上传已中止: 'Upload aborted',
  社区版单副本只读派生索引: 'Community edition, single-replica read-only derived index',
  '审查结果按严重程度分级 (Critical/High/Medium/Low)':
    'Findings are graded by severity (Critical/High/Medium/Low)',
  '生产默认；不参与就绪判定，不影响任务执行':
    'Production default; not used for readiness and does not affect task execution',
  生成密钥: 'Generate secret',
  生成密钥失败: 'Failed to generate the secret',
  '实现 CRUD API 路由 (Blueprint)': 'Implement CRUD API routes (Blueprint)',
  '使用 Google Authenticator、Microsoft Authenticator 或 1Password 等 TOTP 应用扫描/录入密钥。':
    'Scan or enter the secret in a TOTP app such as Google Authenticator, Microsoft Authenticator or 1Password.',
  '输入 6 位动态码': 'Enter the 6-digit code',
  '输入 App 显示的 6 位动态码': 'Enter the 6-digit code shown in the app',
  '输入标签，逗号分隔': 'Enter tags, comma separated',
  '输入查询，返回业务概念 + 整理知识 + 原始依据...':
    'Enter a query to get business concepts + organized knowledge + raw evidence...',
  输入查询词后开始事实知识查询: 'Enter a query to start the factual knowledge search',
  输入查询词后开始语义检索: 'Enter a query to start semantic retrieval',
  '输入查询文本，语义检索证据...': 'Enter a query to retrieve evidence semantically...',
  '输入项目名称（可选，留空自动生成）': 'Project name (optional, generated automatically if blank)',
  输入新项目名称: 'Enter the new project name',
  所属领域: 'Domain',
  提交修复失败: 'Failed to submit the fix',
  添加概念: 'Add concept',
  添加能力: 'Add capability',
  添加业务概念: 'Add business concept',
  '条 ·': 'items ·',
  '条 · 创建于': 'items · created at',
  '同义词（逗号分隔）': 'Synonyms (comma separated)',
  '图投影：': 'Graph projection: ',
  图投影状态: 'Graph projection status',
  图形验证码: 'Captcha',
  托管实例: 'Managed instance',
  '外部托管 Neo4j，只读派生投影': 'Externally managed Neo4j, read-only derived projection',
  未启用: 'Disabled',
  未提供: 'Not provided',
  '未完成完整验证：可能缺少 TypeScript/依赖、测试运行器缺失，或该语言暂不支持编译验证':
    'Full verification was not completed: TypeScript or dependencies may be missing, the test runner may be unavailable, or the language does not support the compile check',
  '未显式指定（仅注入角色核心技能）': 'Not specified (only core role skills are injected)',
  '未找到相关证据，请尝试不同查询词': 'No matching evidence; try a different query',
  未知: 'Unknown',
  未知原因: 'Unknown reason',
  文件: 'File',
  文件导入失败: 'File import failed',
  文件改动后未重新验证: 'Files changed since the last verification',
  '文件列表：': 'Files: ',
  文件路径: 'File path',
  '文件总数：': 'Total files: ',
  无: 'None',
  无对齐概念: 'No aligned concepts',
  无内容: 'No content',
  无匹配证据: 'No matching evidence',
  无匹配知识条目: 'No matching knowledge entries',
  下载失败: 'Download failed',
  下载文件: 'Download file',
  显示名称: 'Display name',
  相关文件: 'Related files',
  '相似度:': 'Similarity:',
  项目名称已更新: 'Project name updated',
  项目详情: 'Project details',
  项目已删除: 'Project deleted',
  消息详情: 'Message details',
  新建技能配置: 'New skill config',
  新密码: 'New password',
  '新密码（至少 8 位，含字母和数字）': 'New password (at least 8 characters, letters and numbers)',
  '新密码至少 8 位，且需包含字母和数字':
    'The new password must be at least 8 characters and include letters and numbers',
  修改登录密码: 'Change sign-in password',
  修改密码: 'Change password',
  修改密码失败: 'Failed to change the password',
  '续传完成：': 'Resume complete: ',
  续跑失败: 'Resume failed',
  '沿圣路回望每一道陈情——检索、审阅、归档，如祭司整理神谕刻板。':
    'Look back along the sacred road at every petition: retrieved, reviewed and archived, as a priest sorts the oracle tablets.',
  验证并启用: 'Verify and enable',
  验证码: 'Verification code',
  依赖: 'Dependencies',
  '依赖:': 'Depends on:',
  已保存: 'Saved',
  已创建技能配置: 'Skill config created',
  已复制到剪贴板: 'Copied to clipboard',
  已更新技能配置: 'Skill config updated',
  已关闭: 'Disabled',
  已关联: 'Linked',
  已删除技能配置: 'Skill config deleted',
  已删除知识条目: 'Knowledge entry deleted',
  已失联: 'Lost for',
  '已完成的节点不会重跑，只补没跑完的节点（产物已保存为半成品）。':
    'Completed nodes are not rerun; only unfinished nodes are filled in (artifacts are saved as work in progress).',
  '已完成节点的代码已保存到项目（半成品），可在项目页查看或继续修改':
    'Code from completed nodes is saved to the project (work in progress); view or keep editing it on the project page',
  已选择: 'Selected',
  意图解析结果: 'Intent parse result',
  '意图解析失败，请修改描述后重试': 'Intent parsing failed; revise the description and try again',
  '意图驱动 · 众智同舟': 'Intent-driven · Many minds, one boat',
  意图详情: 'Intent details',
  意图已删除: 'Intent deleted',
  '用 LLM 把零散证据去重、合并、结构化，沉淀为可复用的知识条目（存入':
    'Uses an LLM to dedupe, merge and structure scattered evidence into reusable knowledge entries (stored in',
  '用自然语言描述开发任务，例如："@ui-ux-pro-max 帮我用 Python FastAPI 写一个用户登录接口，包含 JWT 认证"（@技能名 可显式调用技能）':
    'Describe your development task in natural language, e.g. "@ui-ux-pro-max build a user login API in Python FastAPI with JWT auth" (@skill-name explicitly invokes a skill)',
  '由用户填写实际模型名，例如 gpt-4o、claude-sonnet-4-5 或中转站模型名':
    'Enter the actual model name, e.g. gpt-4o, claude-sonnet-4-5 or a proxy model name',
  有: 'There are',
  语法: 'Syntax',
  语法错误: 'Syntax error',
  语言: 'Language',
  '原始依据 (RAG)': 'Raw evidence (RAG)',
  再次输入新密码: 'Re-enter the new password',
  '在验证器 App 中手动添加以下密钥（每 30 秒生成 6 位动态码）':
    'Add the following secret manually in your authenticator app (it generates a 6-digit code every 30 seconds)',
  '暂无 prompt 内容，请上传 SKILL.md 文件或手动填写':
    'No prompt content yet; upload a SKILL.md file or fill it in manually',
  暂无检查记录: 'No checks yet',
  暂无审计日志: 'No audit logs yet',
  暂无角色: 'No roles yet',
  暂无团队: 'No teams yet',
  暂无冲突记录: 'No conflicts yet',
  回收站为空: 'Recycle bin is empty',
  该项目的产物未在图投影中关联到概念:
    "This project's artifacts are not linked to any concept in the graph projection",
  该任务暂无子任务节点: 'This task has no subtask nodes yet',
  '没有任务改过这个文件（或图投影中暂无该文件）':
    'No task has modified this file (or it is not in the graph projection yet)',
  '暂无业务概念，点击「添加概念」或先整理知识自动抽取':
    'No business concepts yet; click "Add concept" or organize knowledge first to extract them',
  '暂无整理后的知识条目，点击「整理知识」从证据中提炼':
    'No organized knowledge entries yet; click "Organize knowledge" to distill them from evidence',
  '账户安全 · 多因子认证（TOTP）': 'Account security · Multi-factor authentication (TOTP)',
  '找不到对应的任务（可能是历史数据），请到任务页手动重跑':
    'The matching task was not found (it may be legacy data); rerun it manually on the tasks page',
  '这是半成品项目：任务中断，已完成节点的代码已保留':
    'This is a work-in-progress project: the task was interrupted and code from completed nodes is kept',
  整理知识: 'Organize knowledge',
  '整理知识 (LLMWiki)': 'Organize knowledge (LLMWiki)',
  '正在运行的子任务将继续完成，尚未开始的将被跳过。':
    'Running subtasks will finish; ones that have not started will be skipped.',
  知识库四层架构说明: 'Knowledge base four-layer architecture',
  '知识整理失败（需已注册可用模型 Agent）':
    'Knowledge organization failed (a registered, available model Agent is required)',
  执行已启动: 'Run started',
  只读: 'Read-only',
  '只支持这两种格式：OpenAI 兼容接口选 Chat Completions；Claude/Anthropic 接口选 Messages':
    'Only these two formats are supported: choose Chat Completions for OpenAI-compatible APIs and Messages for Claude/Anthropic APIs',
  智能体: 'Agent',
  智能体功能描述: 'Agent description',
  智能体类型: 'Agent type',
  智能体名称: 'Agent name',
  智能体详情: 'Agent details',
  重命名失败: 'Rename failed',
  重新启动执行: 'Restart the run',
  重新验证失败: 'Re-verification failed',
  '重新验证通过：编译无错误': 'Re-verification passed: no compile errors',
  '重新验证未通过，请看下方错误详情': 'Re-verification did not pass; see the error details below',
  注册: 'Register',
  注册成功: 'Registered',
  '注册失败，请检查后端服务': 'Registration failed; check that the backend is running',
  子任务拆分: 'Subtask breakdown',
  子任务列表: 'Subtask list',
  '字符)': 'chars)',
  字节: 'bytes',
  自动推断: 'Auto-detect',
  '自动修复（只重跑': 'Auto-repair (rerun only',
  '自由输入，如 code_agent、custom_agent': 'Free input, e.g. code_agent, custom_agent',
  总大小: 'Total size',
  'Agent 服务的 HTTP 地址，留空则使用默认值':
    'HTTP address of the Agent service; leave blank to use the default',
  'ALL（全部）': 'ALL',
  'API 地址（Base URL）': 'API address (Base URL)',
  'API 格式': 'API format',
  'API 密钥': 'API key',
  'API 密钥 — 请立即保存': 'API key — save it now',
  'Citizens · 城邦公民': 'Citizens · The city roll',
  'DAG 视图': 'DAG view',
  'EN 切换到英文': 'EN Switch to English',
  'Gallery · 陶绘图谱': 'Gallery · Pottery catalog',
  'GET（只读）': 'GET (read-only)',
  'gpt-4o / claude-sonnet-4-5 / 你的模型名': 'gpt-4o / claude-sonnet-4-5 / your model name',
  'Hestia · 圣火长明': 'Hestia · The eternal flame',
  'https://api.openai.com/v1 或 https://api.anthropic.com':
    'https://api.openai.com/v1 or https://api.anthropic.com',
  'IACP 知识库采用四层体系，各司其职：':
    'The IACP knowledge base uses a four-layer system, each layer with its own job:',
  'Intent Archive · 神谕卷宗': 'Intent Archive · The oracle scrolls',
  'LLM 模型': 'LLM model',
  'LLM 意图解析中...': 'LLM parsing intent...',
  'LLMWiki · 整理知识': 'LLMWiki · Organized knowledge',
  'Ontology · 对齐业务': 'Ontology · Business alignment',
  'OpenAI 兼容接口填到 /v1，如 https://api.openai.com/v1；Anthropic 格式必须填写，如 https://api.anthropic.com':
    'For OpenAI-compatible APIs use the /v1 path, e.g. https://api.openai.com/v1; the Anthropic format is required, e.g. https://api.anthropic.com',
  'OpenAI 兼容接口填到 /v1；Anthropic 格式必须填写。OpenAI 兼容格式留空时可按常见模型名推断':
    'OpenAI-compatible APIs use the /v1 path; the Anthropic format is required. If the OpenAI-compatible field is left blank, the value is inferred from common model names',
  'Prompt 内容': 'Prompt content',
  'Prompt 内容（Markdown）': 'Prompt content (Markdown)',
  'RAG · 找依据': 'RAG · Find evidence',
  's 前': 's ago',
  'Scriptorium · 工作之案': 'Scriptorium · The writing desk',
  'Themis · 公正裁断': 'Themis · Impartial judgment',
  'WebSocket 连接错误': 'WebSocket connection error',
  'WebSocket 实时连接已建立': 'WebSocket real-time connection established',
  'WRITE（写入）': 'WRITE',

  // ── 智能体托管 / 知识图谱 / 消息 / 运维中心 / API 文档 ─────────────
  // 这些页面在第十轮之前只有中文文案；词条按「渲染后的完整文本」登记，
  // 段落里被 <strong> 打断的句子按片段登记，拼接后仍是通顺英文。
  注册全局智能体: 'Register global agent',
  新增我的智能体: 'New personal agent',
  托管: 'Managed',
  未运行: 'Not running',
  启动服务: 'Start service',
  'RAG 找依据 · LLMWiki 整理知识 · Ontology 对齐业务 · Neo4j 连关系，像丰饶角般持续沉淀软件交付经验。':
    'RAG for evidence · LLMWiki for curation · Ontology for business alignment · Neo4j for relations — steadily depositing delivery experience like a horn of plenty.',
  '第四层 Neo4j 图关联为派生投影，由意图解析自动注入；上图三张卡片对应可独立统计的前三层事实知识， 图上的概念路径与文件影响面可在「关系图谱」Tab 直接查询。':
    'The fourth layer, the Neo4j graph, is a derived projection injected automatically during intent parsing; the three cards above are the independently counted factual layers. Concept paths and file impact surfaces can be queried directly in the Graph tab.',
  质量检测: 'Quality check',
  '关系图谱 (Neo4j)': 'Graph (Neo4j)',
  四层知识体系说明: 'About the four knowledge layers',
  'Neo4j · 连关系': 'Neo4j · Relations',
  '把概念、文章、证据、任务与文件连成图，作为前三层事实知识的':
    'Links concepts, articles, evidence, tasks and files into a graph that serves as the',
  可重建派生投影: 'rebuildable derived projection',
  '；除意图解析自动注入外，「关系图谱」Tab 提供概念关联路径与文件影响面的只读查询，未启用或查询失败时自动降级。':
    ' of the first three layers. Beyond intent-time injection, the Graph tab offers read-only queries for concept paths and file impact, degrading gracefully when disabled or failing.',
  列表: 'List',
  群聊: 'Group chat',
  角色管理: 'Roles',
  团队管理: 'Teams',
  '运行指标（/ops/metrics）': 'Runtime metrics (/ops/metrics)',
  刷新指标: 'Refresh metrics',
  运行档: 'Profile',
  任务数: 'Tasks',
  成功率: 'Success rate',
  暂无任务数据: 'No task data yet',
  'Outbox 状态': 'Outbox status',
  '发布延迟（均值 / 峰值）': 'Publish latency (avg / peak)',
  暂无样本: 'No samples yet',
  幂等记录: 'Idempotency records',
  跨档隔离违规: 'Cross-profile isolation violations',
  图投影最近同步: 'Last graph projection sync',
  未同步: 'Not synced',
  被吞异常: 'Swallowed exceptions',
  次: 'times',
  生成时间: 'Generated at',
  审计哈希链: 'Audit hash chain',
  保留: 'Retention',
  天: 'days',
  清理过期日志: 'Purge expired logs',
  校验范围: 'Verification range',
  条: 'entries',
  校验完整性: 'Verify integrity',
  操作者: 'Actor',
  动作: 'Action',
  对象: 'Target',
  '点击「校验完整性」重放审计日志的哈希链，检测历史记录是否被篡改。':
    'Click “Verify integrity” to replay the audit hash chain and detect tampering.',
  'Api Reference · 碑铭契约': 'Api Reference · The Inscribed Contract',
  '每一条接口都如碑铭般庄重镌刻——契约稳定、语义清晰，代代智能体由此对齐。':
    'Every endpoint is engraved like an inscription — a stable contract with clear semantics that generations of agents align to.',
};
