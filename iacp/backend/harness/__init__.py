"""实验设施包（研究代码，不属于生产应用包 ``app``）。

这里放的是**只服务于论文实验**的代码：对照实验的任务集、判定器、六臂阶梯、
经验博弈分析。它们曾被放在 ``app/pro/experiments.py`` 里，属于"研究代码住在
生产包内"——生产镜像多背一份只跑过论文的代码，阅读的人也分不清哪条路径在
线上真的会被调用。

约定（与搬出前一致）：

- 只允许向下依赖 ``app.*``（读模型配置、策略纯函数），**不允许** ``app`` 反向
  导入本包；生产包内出现 ``harness`` 导入即为分层破坏；
- 不写任何业务状态（Task / SubTask / Checkpoint），只写 ``experiments/results``；
- 镜像构建时整个目录被排除（见 ``backend/Dockerfile`` 的 ``.dockerignore`` 口径），
  实验要跑就在源码环境里跑。

历史路径 ``app.pro.experiments`` / ``app.pro.empirical_game`` 已删除：保留兼容
shim 等于把研究代码又缝回生产包，脚本与用例统一改成 ``from harness import ...``。
"""
