-- ============================================================
-- IACP SQLite 全量结构引导脚本（幂等）
-- 目标结构 = alembic head 9b0c1d2e3f4a
-- 合并自：2f6aeedcd263 → 3a1b2c3d4e5f → 5c7d9e1f2a3b
--         → 7f8a9b0c1d2e → 9b0c1d2e3f4a
--
-- 行为：
--   新库：建出全部 13 张表 + 全部索引 + 全部后加列，零错误。
--   旧库：已存在的表/索引/列报错后跳过，只补齐缺失项。
--
-- 执行方式（关键：遇到重复报错继续执行，不中断）：
--   sqlite3 <db文件> < bootstrap_schema.sql
--   sqlite3 CLI 默认 .bail off，duplicate column 只会打印错误并继续。
--   若用 Python sqlite3.executescript，单条报错会中断，需逐条 try/except，
--   可使用本文件末尾注释中的执行片段。
-- ============================================================

PRAGMA foreign_keys = OFF;

-- ---------- 1. 初始表结构（对应 2f6aeedcd263，不含后加列） ----------

CREATE TABLE IF NOT EXISTS agents (
    name VARCHAR NOT NULL,
    type VARCHAR NOT NULL,
    model VARCHAR NOT NULL,
    api_format VARCHAR NOT NULL,
    api_key_hash VARCHAR NOT NULL,
    capabilities JSON,
    description VARCHAR,
    status VARCHAR,
    endpoint VARCHAR NOT NULL,
    last_heartbeat DATETIME,
    id VARCHAR NOT NULL,
    created_at DATETIME,
    updated_at DATETIME,
    PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS knowledge_articles (
    title VARCHAR NOT NULL,
    summary VARCHAR,
    content TEXT,
    tags JSON,
    domain VARCHAR,
    evidence_ids JSON,
    concept_ids JSON,
    source_count INTEGER,
    owner_id VARCHAR,
    id VARCHAR NOT NULL,
    created_at DATETIME,
    updated_at DATETIME,
    PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS messages (
    id VARCHAR NOT NULL,
    msg_id VARCHAR NOT NULL,
    session_id VARCHAR NOT NULL,
    sender_id VARCHAR NOT NULL,
    receiver_id VARCHAR NOT NULL,
    performative VARCHAR NOT NULL,
    content JSON,
    in_reply_to VARCHAR,
    timestamp DATETIME NOT NULL,
    PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS ontology_concepts (
    name VARCHAR NOT NULL,
    definition VARCHAR,
    synonyms JSON,
    domain VARCHAR,
    parent_id VARCHAR,
    relations JSON,
    id VARCHAR NOT NULL,
    created_at DATETIME,
    updated_at DATETIME,
    PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS projects (
    name VARCHAR NOT NULL,
    description VARCHAR,
    files JSON,
    file_count INTEGER,
    total_size INTEGER,
    id VARCHAR NOT NULL,
    created_at DATETIME,
    updated_at DATETIME,
    PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS skill_configs (
    name VARCHAR NOT NULL,
    display_name VARCHAR NOT NULL,
    description VARCHAR,
    enabled BOOLEAN,
    content TEXT,
    config JSON,
    id VARCHAR NOT NULL,
    created_at DATETIME,
    updated_at DATETIME,
    PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS system_config (
    key VARCHAR NOT NULL,
    value VARCHAR NOT NULL,
    PRIMARY KEY (key)
);

CREATE TABLE IF NOT EXISTS users (
    username VARCHAR(50),
    password_hash VARCHAR(255),
    nickname VARCHAR(100),
    email VARCHAR(200),
    role VARCHAR(20) NOT NULL,
    status VARCHAR(20) NOT NULL,
    id VARCHAR NOT NULL,
    created_at DATETIME,
    updated_at DATETIME,
    PRIMARY KEY (id),
    UNIQUE (username)
);

CREATE TABLE IF NOT EXISTS intents (
    user_input VARCHAR NOT NULL,
    parsed JSON,
    intent_type VARCHAR,
    status VARCHAR,
    confidence FLOAT,
    id VARCHAR NOT NULL,
    created_at DATETIME,
    updated_at DATETIME,
    PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS refresh_tokens (
    id VARCHAR NOT NULL,
    user_id VARCHAR NOT NULL,
    token VARCHAR(500) NOT NULL,
    expires_at DATETIME NOT NULL,
    revoked BOOLEAN,
    created_at DATETIME,
    PRIMARY KEY (id),
    UNIQUE (token),
    FOREIGN KEY (user_id) REFERENCES users (id)
);

CREATE TABLE IF NOT EXISTS tasks (
    intent_id VARCHAR,
    dag_definition JSON,
    status VARCHAR,
    id VARCHAR NOT NULL,
    created_at DATETIME,
    updated_at DATETIME,
    PRIMARY KEY (id),
    FOREIGN KEY (intent_id) REFERENCES intents (id)
);

CREATE TABLE IF NOT EXISTS subtasks (
    task_id VARCHAR,
    agent_id VARCHAR,
    node_id VARCHAR,
    description VARCHAR,
    status VARCHAR,
    dependencies JSON,
    input_data JSON,
    output_data JSON,
    error_message VARCHAR,
    started_at DATETIME,
    completed_at DATETIME,
    id VARCHAR NOT NULL,
    created_at DATETIME,
    updated_at DATETIME,
    PRIMARY KEY (id),
    FOREIGN KEY (agent_id) REFERENCES agents (id),
    FOREIGN KEY (task_id) REFERENCES tasks (id)
);

-- ---------- 2. 初始索引 ----------

CREATE UNIQUE INDEX IF NOT EXISTS ix_ontology_concepts_name ON ontology_concepts (name);
CREATE UNIQUE INDEX IF NOT EXISTS ix_skill_configs_name ON skill_configs (name);

-- ---------- 3. 后加列（旧库已存在时报 duplicate column，跳过即可） ----------

-- 来自 2f6aeedcd263 末尾的兼容补列
ALTER TABLE intents ADD COLUMN semantic_context JSON;

-- 来自 3a1b2c3d4e5f
ALTER TABLE agents ADD COLUMN api_key_prefix VARCHAR NOT NULL DEFAULT '';

-- 来自 5c7d9e1f2a3b
ALTER TABLE agents ADD COLUMN base_url VARCHAR NOT NULL DEFAULT '';
ALTER TABLE agents ADD COLUMN last_error VARCHAR;
ALTER TABLE intents ADD COLUMN project_id VARCHAR;

-- 来自 7f8a9b0c1d2e
ALTER TABLE projects ADD COLUMN owner_id VARCHAR;
ALTER TABLE intents ADD COLUMN owner_id VARCHAR;
ALTER TABLE tasks ADD COLUMN owner_id VARCHAR;

-- 来自 9b0c1d2e3f4a
ALTER TABLE agents ADD COLUMN auth_token_enc VARCHAR NOT NULL DEFAULT '';

-- ---------- 4. 后加索引 ----------

CREATE INDEX IF NOT EXISTS ix_projects_owner_id ON projects (owner_id);
CREATE INDEX IF NOT EXISTS ix_intents_owner_id ON intents (owner_id);
CREATE INDEX IF NOT EXISTS ix_tasks_owner_id ON tasks (owner_id);
CREATE INDEX IF NOT EXISTS ix_knowledge_articles_owner_id ON knowledge_articles (owner_id);

-- 来自 c3d4e5f6a7b8：执行引擎/消息查询热路径
CREATE INDEX IF NOT EXISTS ix_subtasks_task_id ON subtasks (task_id);
CREATE INDEX IF NOT EXISTS ix_tasks_intent_id ON tasks (intent_id);
CREATE INDEX IF NOT EXISTS ix_messages_session_id ON messages (session_id);

-- ---------- 5. 标记迁移版本为 head ----------

CREATE TABLE IF NOT EXISTS alembic_version (
    version_num VARCHAR(32) NOT NULL PRIMARY KEY
);
DELETE FROM alembic_version WHERE version_num <> 'c3d4e5f6a7b8';
INSERT OR IGNORE INTO alembic_version (version_num) VALUES ('c3d4e5f6a7b8');

-- ============================================================
-- 若用 Python 执行（逐条 try/except，报错跳过）：
--
-- import sqlite3, re
-- sql = open('bootstrap_schema.sql', encoding='utf-8').read()
-- # 去掉整行注释后按分号切分
-- statements = [s.strip() for s in re.sub(r'--[^\n]*', '', sql).split(';') if s.strip()]
-- conn = sqlite3.connect('iacp_new.db')
-- for s in statements:
--     try:
--         conn.execute(s)
--     except sqlite3.Error as e:
--         print('SKIP:', str(e))
-- conn.commit(); conn.close()
-- ============================================================
