# 后端性能基线（perf baseline）

- 机器口径说明：本机开发环境（Windows，uvicorn + 本机 PostgreSQL + Redis）；
- 数据由 `scripts/perf_baseline.py` 生成：每个端点 30 次只读 GET（并发 5），
  统计 p50 / p95 / max 延迟（毫秒，含响应体读取）；
- 每次运行在文件末尾追加一节，不做覆盖；脚本不写数据库。

## 2026-12-03 20:20:13 UTC+8

- 基线地址：http://127.0.0.1:8010；每端点 30 次只读 GET，并发 5；延迟单位毫秒（p50/p95 为线性插值百分位）。

| 端点 | 样本数 | 失败数 | p50 (ms) | p95 (ms) | max (ms) |
|---|---|---|---|---|---|
| GET /health | 30 | 0 | 18.6 | 22.0 | 22.8 |
| GET /api/v1/projects?page=1&page_size=10 | 30 | 0 | 18.7 | 23.0 | 23.6 |
| GET /api/v1/knowledge/stats | 29 | 1 | 10.9 | 193.7 | 194.3 |
