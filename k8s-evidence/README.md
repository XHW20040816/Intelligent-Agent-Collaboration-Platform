# k8s-evidence

这里只保留说明文件。**验证产物（`*.json`）不随仓库分发**，原因：

- 它们是运行态快照，会随集群、镜像 tag 与时间变化，提交进 Git 只会制造噪声；
- CI 已经把 `k8s-evidence/` 作为 GitHub Actions artifact 归档，需要时从对应
  workflow run 下载即可；
- 本地复跑时，脚本会把结果写回本目录，文件被 `.gitignore` 忽略，不会误提交。

## 复现

```bash
# 集群部署与运行态断言
python iacp/scripts/k8s_verify.py --namespace iacp --json-out k8s-evidence/kind.json

# 组件真实执行、扩缩容、回滚、Kafka 等专项验证见
# docs/文档汇编/17_运行时行为验证.md 与 docs/文档汇编/18_组件真实执行验证.md
```

CI 归档位置：`.github/workflows/ci.yml`、`k8s-runtime.yml`、`deploy-k8s.yml`
中的 `actions/upload-artifact` 步骤（artifact 名以 `k8s-evidence` 开头）。
