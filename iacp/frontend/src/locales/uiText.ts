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
  '以自然语言意图驱动，编排多智能体协作交付软件；由三层知识库持续沉淀经验—— RAG 找依据 · LLMWiki 整理 · Ontology 对齐业务。':
    'Natural-language intents orchestrate multi-agent software delivery, while a three-layer knowledge base accumulates experience: RAG for evidence, LLMWiki for curation, Ontology for business alignment.',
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
  'Knowledge Base · 三层知识架构': 'Knowledge Base · three-layer architecture',
  'RAG 负责找依据 · LLMWiki 整理知识 · Ontology 对齐业务，像丰饶角般持续沉淀软件交付经验。':
    'RAG finds evidence, LLMWiki curates knowledge, Ontology aligns business; experience accumulates over time.',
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
  停止心跳: 'Stop heartbeat',
  心跳未启动: 'Heartbeat not started',
  加载项目列表失败: 'Failed to load project list',
  注册智能体: 'Register agent',
  演示模式: 'Demo mode',
  模型: 'Model',
  心跳周期: 'Heartbeat interval',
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
  三层查询: 'Three-layer query',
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
  编译未通过: 'Build failed',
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
};
