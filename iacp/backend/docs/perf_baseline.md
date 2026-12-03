# 后端性能基线（perf baseline）

- 机器口径说明：本机开发环境（Windows，uvicorn + 本机 PostgreSQL + Redis）；
- 数据由 `scripts/perf_baseline.py` 生成：每个端点 30 次只读 GET（并发 5），
  统计 p50 / p95 / max 延迟（毫秒，含响应体读取）；
- 每次运行在文件末尾追加一节，不做覆盖；脚本不写数据库。

## 已知口径备注（重要）

1. **knowledge/stats 的 p95 长尾**：两轮测量均稳定出现 ~200ms 的偶发慢请求
   （概率 ~3%，p50 仅 6–11ms）。复测 90 次中 0 失败，首轮出现的 1 次 500
   为瞬时异常、未复现。长尾原因未定位（疑似 ChromaDB 计数或事件循环
   GC），列为后续观察项，不作为容量结论依据。
2. **首屏前端体积口径**：vite manualChunks + 路由懒加载后，首屏 JS 约
   1.56MB（index 210 + antd 1013 + react-vendor 179 + vendor 154 KB），
   Monaco（3.8MB + 语言 worker）与流程图画布（graph 124KB）按需加载。
   "主包 5096→210KB"是入口 chunk 的数字，勿表述为首屏总量缩减比例；
   首屏总下载量约从 18.5MB 降至 1.56MB（未压 gzip 口径）。

## 2026-12-03 20:20:13 UTC+8

- 基线地址：http://127.0.0.1:8010；每端点 30 次只读 GET，并发 5；延迟单位毫秒（p50/p95 为线性插值百分位）。

| 端点 | 样本数 | 失败数 | p50 (ms) | p95 (ms) | max (ms) |
|---|---|---|---|---|---|
| GET /health | 30 | 0 | 18.6 | 22.0 | 22.8 |
| GET /api/v1/projects?page=1&page_size=10 | 30 | 0 | 18.7 | 23.0 | 23.6 |
| GET /api/v1/knowledge/stats | 29 | 1 | 10.9 | 193.7 | 194.3 |

## 2026-12-03 21:02:41 UTC+8

- 基线地址：http://127.0.0.1:8010；每端点 30 次只读 GET，并发 5；延迟单位毫秒（p50/p95 为线性插值百分位）。

| 端点 | 样本数 | 失败数 | p50 (ms) | p95 (ms) | max (ms) |
|---|---|---|---|---|---|
| GET /health | 30 | 0 | 13.3 | 25.6 | 76.5 |
| GET /api/v1/projects?page=1&page_size=10 | 30 | 0 | 13.1 | 19.7 | 21.4 |
| GET /api/v1/knowledge/stats | 30 | 0 | 6.2 | 198.7 | 273.0 |
