import glob
import os
import sys
from urllib.parse import urlparse

from loguru import logger
from pydantic_settings import BaseSettings

# HuggingFace 端点与缓存目录只在这里决定一次。embedding.py 与 rag.py 若各自写 os.environ.setdefault，生效值取决于导入顺序：
# 先导入 embedding 会把 rag 设的镜像站覆盖回官方域名，表现为"模型下载卡住/超时"随机出现。
# 默认走镜像站：huggingface.co 在国内基本不可达，每次加载嵌入模型都要先对 Hub
# 发 HEAD 请求并卡满 10s × 重试；需要官方源时显式设 HF_ENDPOINT 覆盖。
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
# 缓存目录默认落在 backend/.cache/huggingface（容器内 /app/.cache/huggingface），
# compose 里把它挂成共享卷：多个 worker 只下载一次模型，不会各自拉一份。
os.environ.setdefault(
    "HF_HOME",
    os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", ".cache", "huggingface")
    ),
)

# 本地已有完整嵌入模型时强制离线：huggingface_hub 即使命中缓存也会先向 Hub 校验
# 版本，断网/被墙时每次加载都白等 10s 并刷一堆连接超时日志。缓存缺失时不设，
# 仍然允许按 HF_ENDPOINT 下载。
_EMBED_MODEL_DIR = os.path.join(
    os.environ["HF_HOME"],
    "hub",
    "models--sentence-transformers--paraphrase-multilingual-MiniLM-L12-v2",
)
if glob.glob(os.path.join(_EMBED_MODEL_DIR, "snapshots", "*", "model.safetensors")):
    os.environ.setdefault("HF_HUB_OFFLINE", "1")


class Settings(BaseSettings):
    database_url: str = "postgresql+asyncpg://iacp:iacp_dev@localhost:5432/iacp"
    redis_url: str = "redis://localhost:6379/0"

    # ── 统计读路径：只读库与聚合缓存 ────────────────────────────────
    # 留空 = 与主库共用连接；配置后 /ops 的聚合查询走只读库，避免"看报表"
    # 和业务写入抢同一个连接池（主从延迟只影响报表新鲜度，不影响业务正确性）。
    database_read_url: str = ""
    # /ops/metrics 结果缓存秒数：0 = 关闭（默认，本地与测试要看到实时数）；
    # 生产建议 15~30，把每分钟一次的巡检压成"每桶只算一次聚合"。
    ops_metrics_cache_ttl_seconds: int = 0

    # ── 成本计量与租户预算 ─────────────────────────────────────────
    # 关闭后仍记账（便于事后核对），但不做调用前拦截。
    llm_usage_metering_enabled: bool = True
    # 厂商不回传 usage 时按"字符/token"估算，中文场景取 4 是偏低估值（不虚报账单）
    llm_usage_chars_per_token: int = 4
    # 未单独配置 tenant_budgets 时给新主体的默认月度上限（0 = 只记账不拦）
    llm_default_monthly_budget: float = 0.0

    # ── 告警通道 ───────────────────────────────────────────────────
    alert_email_enabled: bool = True
    alert_webhook_timeout_seconds: float = 5.0

    # ── 后端意图解析模型（数据库 Agent 配置不可用时回退） ───
    llm_provider: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_base_url: str = ""
    llm_api_format: str = "openai_chat"

    # ── 日志 ────────────────────────────────────────────────────────
    # 控制台日志级别：开发期可设 DEBUG 观察全量输出；生产部署默认 INFO，
    # 避免 DEBUG 级别刷屏拖慢 stdout。文件日志始终 INFO（见下方 logger.add）。
    console_log_level: str = "INFO"

    # ── 安全 ────────────────────────────────────────────────────────
    encryption_key: str = ""

    # ── CORS ────────────────────────────────────────────────────────
    cors_origins: str = "http://localhost:5173"

    # ── API 文档开关 ────────────────────────────────────────────────
    # 公网部署时 /docs 与 /openapi.json 会暴露完整 API 面（含参数结构、
    # 错误语义），生产环境应关闭：nginx 层屏蔽 + 这里双保险。
    # 默认关闭，避免忘记配置时把完整 API 面暴露到公网；
    # 本地开发在 .env 中显式设 DOCS_ENABLED=true。
    docs_enabled: bool = False

    # ── RAG 检索 ────────────────────────────────────────────────────
    # 混合检索开关：向量召回（多语言 MiniLM）+ BM25 词面召回加权融合
    # （0.6 向量相似度 + 0.4 BM25 归一化分，融合分保持在 0..1，前端按
    # "相似度"展示）。动机：口语化说法与技术术语之间存在语义断层
    # （实测纯向量对口语化短查询 Recall@5 仅 0.750），BM25 补词面通路。
    # 评测与改进前后对比见 iacp/scripts/rag_recall_eval.py 与
    # README 附录 A §5。
    rag_hybrid_enabled: bool = True

    # RAG 是意图解析的"增强项"，必须在有界时间内降级：嵌入模型未缓存时首次
    # 加载要向 HuggingFace 拉 400MB 权重，网络受限环境下不发超时，它会把整条
    # 提交需求接口拖到分钟级（实测 300s 客户端先断、nginx 499）。
    # 超时后本进程内暂停 RAG 一段时间，避免每个意图都重新付一次等待成本。
    rag_retrieve_timeout_seconds: float = 20.0
    rag_degrade_cooldown_seconds: float = 120.0

    # ── 并发闸门 ────────────────────────────────────────────────────
    # 单进程同时推进的任务数 / 子任务数。上限之和要明显小于
    # DB_POOL_SIZE + DB_MAX_OVERFLOW，否则队列只是从"闸门前"挪到"连接池里"。
    concurrency_max_tasks: int = 4
    concurrency_max_subtasks: int = 8
    concurrency_max_evidence: int = 2
    # 排队上限；超过则任务/子任务以"系统繁忙"明确失败，而不是无限期挂着
    concurrency_wait_timeout: int = 900
    # >0 启用跨进程全局子任务上限（Redis 租约信号量）；0 = 只做单进程闸门
    concurrency_global_subtasks: int = 0

    # ── 提交限流（成本保护）─────────────────────────────────────────
    # 并发闸门只限制"同时跑几个"，排队中的任务最终仍会跑完并消耗 LLM token。
    # 按用户限制每小时的意图解析 / 任务执行提交次数，0 = 关闭。
    submit_limit_window_seconds: int = 3600
    submit_intent_limit: int = 30
    submit_task_limit: int = 30
    # 手动「重新验证」会跑 compileall / tsc，开启启动验证后还会执行项目代码。
    # 这是可被登录用户反复点击的 CPU 入口，单独限流，避免和任务额度互相挤占。
    submit_verify_limit: int = 20
    # 上传是磁盘写入口：无配额时单个账号可循环写满 uploads 卷。
    submit_upload_limit: int = 30
    # 知识整理会对最多 top_n 条证据发真实 LLM 请求，与意图解析同属成本入口。
    submit_organize_limit: int = 10
    # Redis 降级预案（默认关闭，保持 fail-closed）：
    # Tair 故障且确认监控/就绪探针已摘流量时，可临时开启，让多 worker 的
    # 计数退化为进程内兜底，避免全站 503。代价是每个 worker 独立计数，
    # 实际限流阈值会放大 WEB_CONCURRENCY 倍，故障恢复后必须立刻关掉。
    limits_fail_open_on_redis_error: bool = False
    # 每用户 WebSocket 连接上限：每条连接占一个 Redis pubsub，无上限可耗尽连接数
    ws_max_connections_per_user: int = 5

    # ── 沙箱编译验证 ────────────────────────────────────────────────
    # 生成的项目必须真的编译得过，否则"能跑"只是口头承诺。
    sandbox_enabled: bool = True
    # 真启动入口进程几秒，验证"能起来"。执行 LLM 生成的代码有风险，默认关闭
    sandbox_run_enabled: bool = False
    # 真导入入口模块（会执行模块顶层代码）。跨文件 import 的静态检查已能覆盖
    # 绝大多数问题，所以真实执行默认关闭；开启后子进程只拿到最小环境变量。
    sandbox_import_exec: bool = False
    sandbox_timeout: int = 120
    sandbox_run_timeout: int = 8
    # 真正运行项目自带测试（pytest / npm test）。默认开启：只编译不跑测试，
    # 无法回答"功能是否正确"，产物正确性会退化成 LLM 自评。
    sandbox_test_enabled: bool = True
    sandbox_test_timeout: int = 60
    # 宿主路径（Docker 不可用/关闭）验证带第三方依赖的项目时，先把
    # requirements.txt 装到项目内临时目录，再跑 import/测试/启动。
    # 只允许 wheel（--only-binary），装不上则如实降级，不把环境问题当代码错误。
    sandbox_install_deps: bool = True
    sandbox_install_timeout: int = 120
    # 验证不通过时，自动把错误回灌给产出该文件的节点重试一次
    sandbox_repair_enabled: bool = True
    # OS 级资源限制（Windows Job Object / Unix setrlimit）：
    # 只限制 CPU、内存和进程数，不隔离网络与文件系统。
    sandbox_memory_mb: int = 512
    sandbox_cpu_limit_seconds: int = 90
    sandbox_max_processes: int = 16
    # 拿不到 Job Object（例如父进程已在 Windows Job 中）时：
    # False = 降级执行并在结论里记 degraded；True = 拒绝执行生成代码。
    # 代码默认 False 只服务"没有 .env 的裸跑"（本机调试脚本、单测）；对外部署
    # 一律走 .env.example 的 true，且 ENVIRONMENT=production 时由
    # _ensure_sandbox_isolation 在启动期强制为 true，不依赖这里的默认值。
    sandbox_require_limits: bool = False
    # ── 容器隔离（网络 + 文件系统）─────────────────────────────────
    # off = 不用容器；auto = Docker 可用就在容器内执行生成代码，否则回退
    # 主机进程限制并如实记 degraded；on = 必须容器，拿不到就拒绝执行。
    # 默认 on（fail-closed）：主机模式不隔离网络/文件系统，开启执行生成代码
    # 时等于把主机暴露给用户项目。要用主机回退必须显式设为 auto，风险自负。
    sandbox_docker_isolation: str = "on"
    sandbox_docker_build_timeout: int = 240
    sandbox_docker_python_image: str = "python:3.12-slim"
    sandbox_docker_node_image: str = "node:20-bookworm-slim"
    sandbox_docker_cpus: float = 1.0

    # ── messages 表维护 ─────────────────────────────────────────────
    # 协议审计日志会随时间无限增长（每个 REQUEST/INFORM/LLM 调用都落库）
    message_cleanup_enabled: bool = True
    message_retention_days: int = 30      # <=0 关闭按时间清理
    message_max_per_session: int = 500    # <=0 关闭按会话条数清理
    message_cleanup_interval: int = 3600
    message_cleanup_batch: int = 500
    message_cleanup_max_sessions: int = 50

    # ── 部署环境与安全默认值 ────────────────────────────────────────
    # development / production。production 下缺少关键安全配置时启动失败，
    # 而不是带病运行（生成临时 JWT 密钥、允许首个注册者成为管理员）。
    environment: str = "development"

    # ── Agent 配置 ──────────────────────────────────────────────────
    agent_heartbeat_interval: int = 30
    agent_offline_timeout: int = 90
    execution_timeout: int = 300
    task_timeout: int = 3600
    max_retries: int = 3
    # 执行进程崩溃后，看门狗把 running 任务重新投递（DB 行即持久化队列）。
    # 超过重试上限才收敛为 failed，避免"必崩任务"无限重投。
    orphan_requeue_enabled: bool = True
    orphan_requeue_max_attempts: int = 3

    # ── 双执行面（Flash / Pro） ────────────────────────────────────
    # embedded = Web 进程内执行（开发与既有测试的默认行为）；
    # external = Web 进程只做路由，Flash/Pro 由独立 Worker 执行（生产/Compose）。
    execution_mode: str = "embedded"
    # 未传档位时的缺省值：保持旧客户端行为
    default_runtime_profile: str = "flash"
    # Flash Worker 从 Redis 队列取任务；队列不可用时回退 DB 轮询
    flash_queue_key: str = "iacp:flash:queue"
    flash_worker_poll_seconds: float = 2.0
    # Pro Worker 消费 execution.requested 的轮询兜底间隔
    pro_worker_poll_seconds: float = 2.0
    # Outbox Relay：扫描 pending 事件的周期、批量与重试上限
    outbox_relay_interval_seconds: float = 1.0
    outbox_relay_batch: int = 50
    outbox_max_retries: int = 10
    # Relay 认领批次后的租约：发布在事务外进行，租约内不会被其他 Relay 重复认领
    outbox_lease_seconds: int = 60
    # Redis Streams 消费者崩溃后，pending 消息被其他消费者接管前的空闲时间
    pro_stream_claim_idle_ms: int = 60000
    # Pro 持久化数据保留期（幂等记录 / 已发布 Outbox / Checkpoint）
    pro_idempotency_retention_days: int = 7
    pro_outbox_retention_days: int = 7
    pro_checkpoint_retention_days: int = 30
    pro_retention_enabled: bool = True
    # 事件总线：auto = 配置了 Kafka 且依赖可用则用 Kafka，否则 Redis Streams
    event_bus: str = "auto"
    kafka_bootstrap_servers: str = ""
    kafka_consumer_group: str = "iacp-pro"
    kafka_auto_offset_reset: str = "earliest"
    # 托管 Kafka（阿里云消息队列 / Confluent / MSK 等）通常要求 SASL/SSL。
    # 取值：PLAINTEXT / SASL_PLAINTEXT / SASL_SSL / SSL
    kafka_security_protocol: str = "PLAINTEXT"
    kafka_sasl_mechanism: str = "PLAIN"
    kafka_sasl_username: str = ""
    kafka_sasl_password: str = ""
    # 事件信封 HMAC 签名密钥；为空时回退 AGENT_TASK_TOKEN。
    # 两者都为空（仅本地演示）时签名关闭，生产必须至少配置一个。
    event_signing_key: str = ""
    # Redis Stream 保留上限。默认 10 万且精确裁剪，避免积压时把未消费事件
    # 近似裁掉、Outbox 却已标记 published。
    event_stream_maxlen: int = 100000
    # 主题名固定，避免各环境漂移
    kafka_topic_execution_requested: str = "iacp.execution.requested"
    kafka_topic_execution_cancel: str = "iacp.execution.cancel_requested"
    kafka_topic_task_status: str = "iacp.task.status_changed"
    kafka_topic_knowledge_requested: str = "iacp.knowledge.organize_requested"
    # ── 执行即学习：Flash 档的自动整理配额 ─────────────────────────────
    # 默认关闭 → flash 只入 RAG 证据、不自动提炼（半闭环）。
    # 打开后：待整理证据累计到 knowledge_auto_organize_min_evidence 条，
    # 借用一次知识 Worker 周期触发 LLMWiki 整理（模型调用走 flash 路径），
    # 让默认档也能"执行 → 证据 → 知识 → 下次上下文"闭合，同时避免每条
    # 任务都触发一次 LLM 提炼（那会把 flash 的成本打爆）。
    knowledge_auto_organize_enabled: bool = False
    knowledge_auto_organize_min_evidence: int = 20
    knowledge_auto_organize_top_n: int = 5
    kafka_topic_ontology_changed: str = "iacp.ontology.changed"
    # Pro 扩展开关：未安装依赖或未配置时保持关闭，主链路不受影响
    pro_langgraph_enabled: bool = True
    # 7.2 Pro 模型统一：profile=pro 的模型调用经 LangChain；依赖缺失时回落原版封装
    pro_langchain_enabled: bool = True
    pro_autogen_enabled: bool = False
    pro_crewai_enabled: bool = False
    pro_autogen_max_rounds: int = 3
    # 7.8 规划/审查节点：Pro 图 build_or_load_plan 阶段对子任务拆解做一轮审查
    pro_plan_review_enabled: bool = False
    # 6.3 修复回路：code 节点验证失败时最大修复轮数（每轮含审查节点诊断）
    pro_repair_max_rounds: int = 2
    # AutoGen/CrewAI 等扩展子流程的单次超时（秒），超时降级内置实现
    pro_extension_timeout_seconds: int = 120
    neo4j_enabled: bool = False
    # true = 图库由托管服务（Aura / 企业版集群）提供，集群内不再部署 StatefulSet。
    # 社区版没有因果集群，多副本只能靠外部托管，这个开关决定清单与配置是否自洽。
    neo4j_managed: bool = False
    neo4j_uri: str = "bolt://localhost:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: str = ""
    # 图投影自动对账：启动后首次延迟 + 周期（秒，<=0 关闭周期；启动仍会跑一次）。
    # Neo4j 是派生索引，"图丢了"不应只能靠人工脚本；但自动对账只补缺失、
    # 不清空图，避免把一次配置失误放大成删库。
    neo4j_reconcile_enabled: bool = True
    neo4j_reconcile_initial_delay_seconds: int = 20
    neo4j_reconcile_interval_seconds: int = 3600
    # 单次对账最多读取的事实行数；超限时结果标 truncated，不谎报"全库一致"
    neo4j_reconcile_max_rows: int = 5000
    # Worker 标识：写入日志与锁，便于定位执行实例
    worker_id: str = ""
    # Agent 注册/心跳共享令牌（为空则拒绝匿名自注册）
    agent_token: str = ""
    # 编排器调用 Agent /task 的任务令牌（为空则回退 agent_token）
    agent_task_token: str = ""
    # 匿名自注册的端点主机白名单（逗号分隔）。为空时只允许回环 / 私网 IP /
    # 无点号的内网服务名；公网域名与公网 IP 一律拒绝，防止把任务流量劫持到
    # 任意外部服务。
    agent_allowed_endpoint_hosts: str = ""
    # 匿名自注册 Agent 的单次任务硬超时（秒）：超过后 Agent 侧取消 LLM 调用
    agent_task_timeout_seconds: int = 300
    # Pro 模型代理令牌有效期（秒）：Agent 用它调用后端 LLM 代理，不再持有厂商密钥
    agent_llm_proxy_token_ttl: int = 900
    # 代理请求体上限：messages 条数、单条 content 与总字符数（防止超大请求打爆内存）
    agent_llm_proxy_max_messages: int = 50
    agent_llm_proxy_max_chars: int = 200000
    # 单 Agent 每分钟调用次数上限；超限返回 429，<=0 表示关闭限流
    agent_llm_proxy_max_requests_per_minute: int = 120
    # 流式调用：Agent 支持 /task/stream（SSE）时，编排器边生成边把文本增量
    # 推到 WS（iacp:subtask:stream 频道）；Agent 未提供该端点时自动回退 /task。
    # 新版 agent_server.py 已内置 /task/stream，旧版 Agent 自动回退。
    agent_stream_enabled: bool = False
    # 用户自建智能体托管：子进程监听地址（默认仅回环，同机/同 Pod 可访问）
    managed_agent_host: str = "127.0.0.1"
    # 落库给调度器的端点主机名；为空沿用 managed_agent_host。
    # 容器栈里子进程要监听 0.0.0.0（managed_agent_host=0.0.0.0），但 0.0.0.0
    # 不能作为被其它容器访问的地址，这里填对 worker 容器可达的主机名（compose 部署填 backend）。
    managed_agent_advertise_host: str = ""
    # 托管子进程注册/心跳的平台地址（含 /api/v1 前缀）。
    # 默认对齐 README 的本地启动端口 8010；容器内可用
    # MANAGED_AGENT_PLATFORM_URL 覆盖为 http://127.0.0.1:8000/api/v1。
    managed_agent_platform_url: str = "http://127.0.0.1:8010/api/v1"
    # 托管进程 stdout/stderr 日志目录；为空则写 backend/logs
    managed_agent_log_dir: str = ""
    # 托管进程数量上限：每个实例是独立 Python + uvicorn 进程，不设上限时
    # 单个账号可以把宿主机内存吃满。全局与单用户两层闸门，超出返回 429。
    managed_agent_max_processes: int = 5
    managed_agent_max_per_user: int = 2

    # ── 首次管理员引导 ──────────────────────────────────────────────
    # 非空时，首个管理员注册必须携带 X-Bootstrap-Token，防止公网部署被抢占。
    # 生产环境该项为必填（见 _ensure_bootstrap_admin_token）：为空时管理员
    # 一旦被禁用/删除，下一个注册者就会被自动提升为 admin。
    bootstrap_admin_token: str = ""

    # ── 注册边界 ────────────────────────────────────────────────────
    # 公开注册开关。默认 True 只对开发/测试友好；生产环境若未显式配置
    # ALLOW_REGISTRATION=true，会由 _apply_production_defaults() 置为 False。
    # 首个管理员引导路径不受此开关影响（仍由 BOOTSTRAP_ADMIN_TOKEN 把关）。
    allow_registration: bool = True
    # 非空时，注册邮箱必须属于这些域名（逗号分隔，如 example.com,corp.cn）。
    # 只约束普通注册，不约束首次管理员引导。
    registration_email_domains: str = ""
    # 关闭公开注册后的"邀请码"：非空时，注册请求在 X-Bootstrap-Token 头里
    # 带上该值即可开通账号（前端注册页的"引导令牌"输入框复用同一请求头）。
    # 为空 + ALLOW_REGISTRATION=false = 完全关闭自助注册。
    registration_invite_code: str = ""
    # Agent 自注册/首次注册的信任根是共享 AGENT_TOKEN。公网可达时，持有该
    # token 的一方可抢占尚未注册的内置 Agent 名称（拿到后续任务的源码）。
    # 默认只接受内网来源（经 Ingress 转发时按 X-Real-IP 判定）；Agent 部署在
    # 集群外网段、确实需要公网注册时，显式设为 false。
    agent_register_internal_only: bool = True

    # ── 产物目录与云上存储 ──────────────────────────────────────────
    # 项目产物根目录：本地默认 backend/../uploads/projects；
    # 云上把 NAS 挂到 /mnt/iacp/projects 后，用 PROJECTS_ROOT 指过去即可。
    projects_root: str = ""
    uploads_root: str = ""
    # 归档存储：local（默认，写本地/挂载盘）或 oss（阿里云 OSS）
    storage_backend: str = "local"
    storage_local_root: str = ""
    oss_endpoint: str = ""
    oss_bucket: str = ""
    oss_access_key_id: str = ""
    oss_access_key_secret: str = ""
    oss_prefix: str = "iacp/"

    # ── 邮件通知（任务终态旁路）─────────────────────────────────────
    # 站内信与浏览器通知都要求页面在线；SMTP 通道负责用户离开后的完成通知。
    # 默认关闭：未配置主机/发件人时不会发出任何连接。
    notify_email_enabled: bool = True
    smtp_enabled: bool = False
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_use_ssl: bool = True
    smtp_start_tls: bool = False
    smtp_timeout: int = 10
    frontend_base_url: str = "http://localhost:5173"
    # 邮件投递保障：指数退避重试、每收件人限流、投递留痕
    email_retry_attempts: int = 3
    email_retry_backoff_seconds: float = 1.0
    # 每收件人每小时最大投递数（含失败），超出后本小时内跳过并留痕
    email_rate_limit_per_hour: int = 10

    # ── 分片上传 ──────────────────────────────────────────────────────
    # 大文件断点续传的总量/单片/分片数上限（普通 /projects/upload 仍走 50MB 限制）
    upload_session_max_bytes: int = 200 * 1024 * 1024
    upload_chunk_max_bytes: int = 8 * 1024 * 1024
    upload_max_chunks: int = 10000
    # 超时未完成的 uploading 会话与其分片目录的周期 GC（用户中途放弃页面时遗留）
    upload_gc_enabled: bool = True
    upload_session_ttl_hours: int = 24
    upload_gc_interval: int = 3600

    # ── 存储配额 ──────────────────────────────────────────────────────
    # 单用户磁盘总配额（已完成项目 total_size + 进行中分片会话声明量）。
    # 产物与分片都在共享卷上，不设上限时一个账号可以循环写入把卷写满，
    # 让所有租户的落盘/DB 写入一起失败。0 表示不限制。
    # 默认 2GB（十进制）：projects.total_size 是 32 位整型列，配额不能超过
    # 2147483647，否则"正好写满"时落库会抛 NumericValueOutOfRange
    # （storage_quota.quota_limit() 会再做一次上限收敛）。
    user_storage_quota_bytes: int = 2_000_000_000

    # ── JWT 认证 ──────────────────────────────────────────────────────
    jwt_secret_key: str = "change-me-to-a-random-secret"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 7
    # 历史配置键：旧版本用它给 refresh 轮换留宽限窗口。当前实现检测到
    # 旧 refresh token 被重放时会撤销该用户全部会话，不再使用该宽限；
    # 保留键是为了兼容已有 .env 与迁移，避免启动时因未知变量报错。
    refresh_rotation_grace_seconds: int = 0
    # 多密钥环（JSON 数组），为空则读 JWT_KEYS_FILE；都没有时退回单密钥
    jwt_key_ring: str = ""
    jwt_keys_file: str = ""
    # 文件密钥环的自动轮换周期（天）；0 表示关闭
    jwt_key_rotate_days: int = 30

    # ── Cookie 认证 ──────────────────────────────────────────────────
    # 前端主通道：JWT 经 HttpOnly Cookie 携带，浏览器脚本无法读取，
    # 避免 XSS 直接窃取持久化 token（localStorage 方案已废弃）。
    # Bearer 头仍保留给脚本/Agent/测试使用。本地 HTTP 开发 secure=False；
    # HTTPS/生产部署必须显式设 COOKIE_SECURE=true。
    cookie_secure: bool = False
    cookie_domain: str = ""
    cookie_samesite: str = "lax"
    # Bearer 兼容开关：True 时登录/刷新响应体回传 token 明文（脚本/CLI 用）。
    # 默认 False——浏览器通道仅凭 Cookie 鉴权，避免 XSS 通过公开的 /auth/refresh
    # 再取回 token 抵消 HttpOnly Cookie 的收益；需要响应体的调用方显式开启。
    auth_tokens_in_body: bool = False
    # 仅在可信反向代理（nginx/Ingress）后开启：开启后才信任 X-Real-IP /
    # X-Forwarded-For 作为客户端 IP。后端被直接访问时必须保持 False，
    # 否则调用方可伪造请求头绕过登录限流与 IP 封禁。
    trust_proxy_headers: bool = False

    # ── 登录风控 ──────────────────────────────────────────────────────
    # 单用户名 5 次失败锁定 300s；同一 IP 20 次、同一设备 10 次失败限流；
    # 用户名失败达 3 次后，登录必须携带算术验证码。
    login_captcha_after: int = 3
    login_ip_max_failures: int = 20
    login_device_max_failures: int = 10
    login_risk_window_seconds: int = 300

    # ── 设备信誉与分级挑战 ─────────────────────────────────────────────
    # 风险分达到 deny 阈值直接拒绝；60% 进入强制 MFA/验证码；30% 需验证码。
    device_risk_deny_score: int = 60
    # 设备信誉低于该值时风险评分额外加权（见 device_risk.assess）
    device_risk_low_trust: int = 40

    # ── IP 封禁（入侵检测基础层） ──────────────────────────────────────
    ip_ban_threshold: int = 50          # 窗口内失败次数达到即封禁
    ip_ban_window_seconds: int = 3600   # 失败计数窗口
    ip_ban_seconds: int = 86400         # 封禁持续时长

    # ── 审计日志 ───────────────────────────────────────────────────────
    audit_retention_days: int = 90      # 保留期，超期由 purge 任务清理
    # 保留期清理任务开关与节拍：多 worker 下由 Redis 锁保证只有一个进程动手
    audit_purge_enabled: bool = True
    audit_purge_interval_seconds: int = 86400
    # 集中采集：非空时每条审计记录追加一行 JSON（含链式哈希）到该文件，
    # 供 Filebeat/Fluent Bit 之类的采集器 tail 后送日志平台；空 = 只落库。
    audit_sink_path: str = ""
    audit_sink_max_bytes: int = 64 * 1024 * 1024
    # refresh_tokens 保留期：过期行一定删；已撤销且超过该天数的行一并删。
    # 这张表每次登录/刷新都新增一行，代码里没有别处删除，必须靠保留策略收敛。
    refresh_token_retention_days: int = 30

    # ── JWT KMS 密钥源 ────────────────────────────────────────────────
    # 空 = 沿用 jwt_keys 内建逻辑；file/env/encrypted_file/remote 显式指定密钥源。
    # encrypted_file：本地文件 AES-256-GCM 信封加密，KEK 取自主密钥（推荐自托管）；
    # remote：密钥环托管到 Vault/云 KMS 网关（HTTP GET/PUT），需配 URL 与 token。
    jwt_kms_provider: str = ""
    # 加密主密钥：32 字节 base64 或 ≥16 字符口令（内部 HKDF-SHA256 派生）
    jwt_kms_master_key: str = ""
    # KEK 轮换过渡：逗号分隔的旧主密钥，仅用于解密存量文件
    jwt_kms_master_key_prev: str = ""
    jwt_kms_remote_url: str = ""
    jwt_kms_remote_token: str = ""
    jwt_kms_remote_timeout: float = 5.0
    # 生产强制：true 时拒绝以明文文件/环境变量作为密钥源启动
    jwt_require_kms: bool = False

    # ── ZIP 内容级检测 ────────────────────────────────────────────────
    # 嵌套归档递归深度上限（zip 套 zip 的炸弹载体）；0 表示不检查嵌套
    zip_max_nested_depth: int = 2
    # 拒绝包含 PE/ELF/Mach-O 魔数的内容（改名 .txt 的可执行载荷）
    zip_reject_executables: bool = True

    # ── 存储回收站 ─────────────────────────────────────────────────────
    # 软删除对象移入 trash/ 前缀并保留 N 天，purge 任务按到期清理
    storage_trash_retention_days: int = 7

    # ── 多智能体竞速 ──────────────────────────────────────────────────
    # 同一子任务可并发分发给多个同类型 Agent，校验后按多数投票/得分择优。
    # 默认关闭：开启后 LLM 成本与耗时随候选数线性上升。
    agent_race_enabled: bool = False
    agent_race_candidates: int = 2
    agent_race_min_agree: int = 1
    # 合并冲突处置策略：
    # accept_winner = 保留胜出者正文、冲突只记账（默认：只保留胜出者正文，不回滚整轮）；
    # rollback = 出现同名符号冲突/整段重写时放弃竞速结果，回滚单 Agent 串行。
    agent_race_conflict_policy: str = "accept_winner"

    # ── 任务分配模式 ───────────────────────────────────────────────────
    # central（默认主线）：集中式合同网授标，创建任务时一次定岗；
    # im_group（对照实验组）：Flash 执行面按 DAG 层建群，编排器只做群消息
    #   服务器，Agent 经 /group/speak 用 LLM 自主表态、多轮自然语言协商；
    #   未认领的节点回退到 central 授标，并在群公约中标注 fallback。
    # 这里只决定"未显式指定模式的新任务"的缺省值；任务一旦创建，模式随
    # dag_definition["team"]["mode"] 固化，执行期不再读全局配置。
    team_mode: str = "central"
    # 对照实验开关：关闭时普通请求只能创建 central 任务，显式请求 im_group
    # 会被拒绝；开启后可在同一进程内按任务选择 im_group，不必重启后端。
    team_experiment_enabled: bool = False
    # 每层协商的发言轮数上限：1=仅自评；2=自评+协商；≥3 时最后一轮为确认
    team_group_max_rounds: int = 3
    # 等待单个 Agent 发言（一次 LLM 调用）的秒数上限，超时记为未响应
    team_group_speak_timeout_seconds: int = 90
    # 每层参与协商的成员上限：控制每轮 LLM 调用数，超出时优先保留能力匹配者
    team_group_max_members: int = 8

    # ── 成功率平滑（Beta 先验） ────────────────────────────────────────
    agent_metrics_prior_alpha: float = 2.0
    agent_metrics_prior_beta: float = 2.0

    # ── 扩缩容看门狗 ──────────────────────────────────────────────────
    # 队列深度超过 scale_up_threshold 时建议扩容（恢复 paused Agent）；
    # 低于 scale_down_threshold 且空闲时缩容（暂停空闲 Agent）。
    autoscaler_enabled: bool = True
    autoscaler_scale_up_threshold: int = 10
    autoscaler_scale_down_threshold: int = 2
    autoscaler_idle_minutes: int = 30
    autoscaler_interval_seconds: int = 60

    model_config = {"env_file": ".env"}


settings = Settings()

DEFAULT_JWT_SECRET = "change-me-to-a-random-secret"


def is_production() -> bool:
    """是否为生产部署（决定安全配置是否 fail-fast）。"""
    return (settings.environment or "").strip().lower() in ("production", "prod")


def _apply_production_defaults() -> None:
    """生产环境的安全默认值：未显式配置时关闭公开注册。

    pydantic-settings 会把来自环境变量 / .env 的字段记入
    ``model_fields_set``，据此区分"没配"与"显式配成 true"：
    ConfigMap/.env 写了 ALLOW_REGISTRATION 就以配置为准，否则生产默认关闭。
    """
    if not is_production():
        return
    explicit = getattr(settings, "model_fields_set", set()) or set()
    if "allow_registration" in explicit or os.environ.get("ALLOW_REGISTRATION"):
        return
    settings.allow_registration = False


def _ensure_bootstrap_admin_token() -> None:
    """生产环境必须显式配置首次管理员引导令牌。

    注册接口在"无活跃管理员"时会把注册者提升为 admin，唯一的闸门就是
    这个令牌。为空时，管理员被禁用/删除后任何能访问注册页的人都能接管
    系统；这类配置缺失无法在运行期补救，只能启动时拒绝。
    """
    if not is_production():
        return
    if (settings.bootstrap_admin_token or "").strip():
        return
    raise RuntimeError(
        "生产环境必须配置 BOOTSTRAP_ADMIN_TOKEN：否则首个（或管理员失效后"
        "的下一个）注册者会被自动提升为管理员。"
    )


def _ensure_jwt_secret() -> None:
    """避免使用公开的默认 JWT 密钥。

    未配置 JWT_SECRET_KEY 时，生成一次随机密钥并持久化到 backend/.jwt_secret，
    保证重启后 token 仍然有效；该文件已被 .gitignore 排除。

    生产环境不生成进程本地密钥：多副本部署时各自生成会导致登录态互不认，
    且密钥散落在容器文件系统里。此时直接拒绝启动，要求显式配置。
    """
    if settings.jwt_secret_key and settings.jwt_secret_key != DEFAULT_JWT_SECRET:
        return

    if is_production():
        raise RuntimeError(
            "生产环境必须显式配置 JWT_SECRET_KEY（且不能使用默认值）。"
            "多副本部署时本地生成的 .jwt_secret 会导致各实例登录态互不认。"
        )

    import secrets as _secrets

    secret_path = os.path.join(os.path.dirname(__file__), "..", ".jwt_secret")
    for _ in range(2):
        try:
            with open(secret_path, "r", encoding="utf-8") as f:
                existing = f.read().strip()
            if existing:
                settings.jwt_secret_key = existing
                return
        except FileNotFoundError:
            pass
        try:
            fd = os.open(secret_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(_secrets.token_urlsafe(48))
            logger.info("[config] 未配置 JWT_SECRET_KEY，已生成 backend/.jwt_secret")
        except FileExistsError:
            continue
        except OSError as e:
            logger.warning(f"[config] 无法写入 .jwt_secret，将使用进程内随机密钥: {e}")
            settings.jwt_secret_key = _secrets.token_urlsafe(48)
            return

    # 理论上不可达；兜底避免继续使用默认值
    settings.jwt_secret_key = _secrets.token_urlsafe(48)


def _ensure_encryption_key() -> None:
    """校验 Agent 密钥加密所用的 ENCRYPTION_KEY。

    未配置时不再让应用"能启动但注册 Agent 必 500"：
    - 生产环境直接拒绝启动（多副本/重启后必须能解开已存密文）；
    - 开发环境生成一次随机密钥并持久化到 backend/.encryption_key，
      保证重启后已下发的 Agent 专属令牌仍可解密。
    """
    if (settings.encryption_key or "").strip():
        return

    if is_production():
        raise RuntimeError(
            "生产环境必须显式配置 ENCRYPTION_KEY（用于加密 Agent API Key 与专属令牌）。"
            "生成方式: python -c \"from cryptography.fernet import Fernet; "
            "print(Fernet.generate_key().decode())\""
        )

    from cryptography.fernet import Fernet

    secret_path = os.path.join(os.path.dirname(__file__), "..", ".encryption_key")
    for _ in range(2):
        try:
            with open(secret_path, "r", encoding="utf-8") as f:
                existing = f.read().strip()
            if existing:
                settings.encryption_key = existing
                return
        except FileNotFoundError:
            pass
        try:
            fd = os.open(secret_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                key = Fernet.generate_key().decode()
                f.write(key)
            settings.encryption_key = key
            logger.info("[config] 未配置 ENCRYPTION_KEY，已生成 backend/.encryption_key")
            return
        except FileExistsError:
            continue
        except OSError as e:
            logger.warning(
                f"[config] 无法写入 .encryption_key，将使用进程内随机密钥: {e}"
            )
            settings.encryption_key = Fernet.generate_key().decode()
            return

    settings.encryption_key = Fernet.generate_key().decode()


def _ensure_cookie_security() -> None:
    """生产环境强制认证 Cookie 走 HTTPS。

    Cookie 是浏览器主认证通道，COOKIE_SECURE=false 时会在明文 HTTP 上传输，
    可被中间人直接窃取。这类配置错误无法在运行期补救，只能启动时拒绝。
    """
    if is_production() and not settings.cookie_secure:
        raise RuntimeError(
            "生产环境必须设置 COOKIE_SECURE=true（HttpOnly 认证 Cookie 仅经 HTTPS 传输）。"
        )


def _ensure_event_signing_key() -> None:
    """生产环境事件总线必须能签名。

    命令信封的 HMAC 密钥缺失时 verify_envelope 会直接放行（否则开发环境
    每次手工 xadd 都要签名）。生产如果两个来源都为空，就等于任何人都能
    通过拿到总线写权限伪造"执行命令"，因此在启动期 fail-fast。
    """
    if not is_production():
        return
    if (settings.event_signing_key or "").strip():
        return
    if (settings.agent_task_token or "").strip():
        return
    raise RuntimeError(
        "生产环境必须配置 EVENT_SIGNING_KEY 或 AGENT_TASK_TOKEN："
        "否则事件总线无法校验命令信封签名，可写总线的人即可伪造执行命令。"
    )


def _ensure_sandbox_isolation() -> None:
    """生产环境执行生成代码时必须有真正的隔离面。

    README 把风险写得很狠（宿主模式只控 CPU/内存/进程数，生成代码可读任意
    文件、可任意出站），但文档不是配置校验：把本机演示用的 .env 拷到服务器，
    或 docker-compose 里那两行注释忘了打开，运行期表现是"一切正常"，只在
    出事时才发现代码跑在宿主机上。这类错误无法在运行期补救，只能启动时拒绝。
    """
    if not is_production() or not settings.sandbox_enabled:
        return

    mode = (settings.sandbox_docker_isolation or "").strip().lower()
    if mode != "on":
        raise RuntimeError(
            "生产环境 SANDBOX_DOCKER_ISOLATION 必须是 on"
            f"（当前 {mode or '空'}）：auto 在没有 Docker 的机器上会静默退回"
            "宿主进程，off 一律宿主；宿主模式不隔离网络与文件系统。"
            "确需关闭生成代码执行时请显式设置 SANDBOX_ENABLED=false。"
        )
    if not settings.sandbox_require_limits:
        raise RuntimeError(
            "生产环境必须设置 SANDBOX_REQUIRE_LIMITS=true：否则拿不到 "
            "Job Object / rlimit 时会降级为无限制执行生成代码，只在 stderr "
            "标 degraded 而不拒绝。"
        )


_LOOPBACK_ORIGIN_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _warn_loopback_only_cors() -> None:
    """生产环境 CORS 白名单仍只有回环地址时显式告警。

    production 下 OriginGuard 不再信任请求 Host，只认 CORS_ORIGINS 与
    FRONTEND_BASE_URL。用真实域名部署但忘了改这两个变量时，表现是"页面能
    打开、所有 POST/PUT/DELETE 一律 403（跨站来源请求已被拒绝）"，从报错
    很难看出是配置问题，所以在启动时把话说清楚。
    """
    if not is_production():
        return
    origins = [o.strip() for o in (settings.cors_origins or "").split(",") if o.strip()]
    extra = (settings.frontend_base_url or "").strip()
    if extra:
        origins.append(extra)
    hosts = {(urlparse(item).hostname or "").lower() for item in origins}
    hosts.discard("")
    if hosts and hosts <= _LOOPBACK_ORIGIN_HOSTS:
        logger.warning(
            "[Config] 生产环境的 CORS 白名单只包含回环地址"
            f"（{', '.join(sorted(hosts))}）：用真实域名访问时所有写请求会被"
            " OriginGuard 判为跨站并返回 403。请把 CORS_ORIGINS / "
            "FRONTEND_BASE_URL 改成浏览器实际访问的 origin。"
        )


def get_worker_count() -> int:
    """推断当前部署的 worker 数；无法判断时按单进程处理。

    多 worker 部署时必须由启动器注入 WEB_CONCURRENCY / UVICORN_WORKERS /
    GUNICORN_WORKERS 之一，否则进程内降级状态会被误用（锁、限流、取消信号）。
    """
    for key in ("WEB_CONCURRENCY", "UVICORN_WORKERS", "GUNICORN_WORKERS"):
        raw = os.environ.get(key)
        if raw:
            try:
                return max(1, int(raw))
            except ValueError:
                continue
    return 1


# ─── 日志轮转配置 ────────────────────────────────────────────────────

LOG_DIR = os.path.join(os.path.dirname(__file__), "..", "logs")
os.makedirs(LOG_DIR, exist_ok=True)

logger.remove()
logger.add(
    sys.stderr,
    format="<green>{time:HH:mm:ss}</green> | <level>{level: <8}</level> | <cyan>{name}</cyan> - <level>{message}</level>",
    level=settings.console_log_level.upper(),
    colorize=True,
)
logger.add(
    os.path.join(LOG_DIR, "iacp_{time:YYYY-MM-DD}.log"),
    rotation="10 MB",
    retention="7 days",
    compression="zip",
    format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {name}:{function}:{line} - {message}",
    level="INFO",
)

_apply_production_defaults()
_ensure_jwt_secret()
_ensure_encryption_key()
_ensure_cookie_security()
_ensure_event_signing_key()
_ensure_bootstrap_admin_token()
_ensure_sandbox_isolation()
_warn_loopback_only_cors()
