# 变异测试报告：`build_changes`（app/core/audit.py）

- 日期：2026-12-03；对象：`app/core/audit.py` 中的纯同步函数 `build_changes`（字段级前后值 diff）
- 工具：mutmut==2.4.4（已装入 `venv`，pip 经代理 `http://127.0.0.1:7890` 安装成功）
- 变异分数：**27/27 killed = 100%**（0 survived / 0 timeout / 0 suspicious）
- 回退方案（手写 `scripts/mutation_sanity.py`）：**未启用**（mutmut 一次安装、一次运行即成功）

## 1. 方法与口径

mutmut 2.4.4 的 `paths_to_mutate` 只有文件粒度、没有 `app/core/audit.py::build_changes`
这样的函数级过滤；且 mutmut 需要就地改写目标文件再逐个还原，直接指向真实业务文件
既会产生大量无关变异噪声（`record`/`list_logs` 等），也有中途异常留下脏业务文件的风险。
因此采用的口径是：

- 新增 `scripts/mutation_target_audit.py`：与 `build_changes` **逐字一致**的函数副本，作为 mutmut 的唯一变异对象；
- 新增 `tests/test_build_changes_copy_sync.py`（守护测试，随常规 CI 运行）：断言副本函数源码与
  真实实现完全一致，防止业务代码演进后副本漂移；一旦不一致，同步后删除 `backend/.mutmut-cache` 重跑；
- 新增 `tests/test_build_changes_mutation.py`（mutmut runner 专项测试）：同一组断言以 fixture 参数化
  覆盖"真实实现 + 变异副本"两份代码——副本上的断言负责杀死变异体，真实实现上的断言保证常规覆盖不回退；
- 真实文件 `app/core/audit.py` 全程未被 mutmut 改写（git status 验证仅新增文件，无 app/ 改动）。

## 2. 配置与复现

`backend/setup.cfg`：

```ini
[mutmut]
paths_to_mutate=scripts/mutation_target_audit.py
runner=python -m pytest -x -q tests/test_build_changes_mutation.py
tests_dir=tests/
```

复现命令（backend 目录，PowerShell）：

```powershell
$env:PYTHONIOENCODING = "utf-8"
$env:Path = "d:\idea项目\毕设(最终版）\iacp\backend\venv\Scripts;" + $env:Path
mutmut run --simple-output   # Windows 下 mutmut 以 shell=True 调 runner，故需保证 PATH 里的 python 是 venv
mutmut results               # 汇总；mutmut result-ids survived/killed 列 ID
mutmut show <id>             # 查看单个变异体 diff
```

注：runner 未使用 mutmut 默认的 `--assert=plain`（pytest 8 已移除该参数）。

## 3. 专项测试覆盖点

`tests/test_build_changes_mutation.py`（13 个用例 × real/copy 两实现 = 27 例，1.0s 跑完）：

无差异返回空、None 入参兜底、before/after 均记录、单侧字段按并集记录（缺侧记 None）、
fields=None 时按排序并集输出、fields 过滤、fields=[] 不记录、值相等跳过（且排在前面的
相等字段不能挡住后面的差异）、redact 掩码 `***` 且 `redacted=True`、redact 空值侧掩码为
空串、redact 无差异不记录、缺侧 + redact 组合、redact=None 不掩码。

## 4. 被杀死的变异（27 个，全部 killed）

mutmut 生成的变异体按类型分组（行号为副本文件）：

| 变异类型 | 变异体（原 → 变异后） | 编号 | 杀死它的测试点 |
|---|---|---|---|
| `or` → `and` | `before or {}` / `after or {}` / `redact or set()` | #1 #3 #5 | None 入参兜底、redact 掩码 |
| 值置 `None` | `before=None`、`after=None`、`redacted=None`、`keys=None`、`changes=None`、`old=None`、`new=None`、赋 `None` 覆盖整个 dict | #2 #4 #6 #9 #10 #11 #12 #24 #27 | None 入参、单侧字段记 None、所有结构性断言 |
| `is not None` → `is None` | fields 判空反转 | #7 | fields 过滤（fields=None 与 fields=["a"] 双侧） |
| `|` → `&` | 字段并集变交集 | #8 | 单侧字段并集记录（两侧键集不相交） |
| `==` → `!=` | 相等判断反转 | #13 | 无差异返回空、值相等跳过 |
| `continue` → `break` | 跳过变中断 | #14 | 相等字段排在差异字段之前的用例 |
| `in` → `not in` | redact 命中反转 | #15 | redact 掩码 / 不掩码两侧 |
| 字典键名变异 | `"before"`→`"XXbeforeXX"` 等 | #16 #19 #22 #25 #26 | 返回结构精确相等断言 |
| 掩码字符串变异 | `"***"`→`"XX***XX"`、`""`→`"XXXX"` | #17 #18 #20 #21 | 掩码 `***` 与空串精确断言 |
| `True` → `False` | `redacted` 标志 | #23 | `redacted: True` 断言 |

## 5. 幸存者分析

- **无幸存变异体**，无需补强测试；`mutmut result-ids survived/timeout/suspicious` 均为空。
- mutmut 2.4.4 未对函数签名的类型注解（`dict | None` 等）生成变异体，因此也不存在
  "惰性注解变异无行为影响"的等价变异噪声。
- 结论：专项测试对 `build_changes` 的行为契约（diff 并集、fields 过滤、redact 掩码与标志、
  相等跳过、None 兜底）达到 100% 关键变异覆盖。

## 6. 产物清单

- `scripts/mutation_target_audit.py`：变异目标副本（与真实实现逐字一致，勿手工改函数体）
- `tests/test_build_changes_mutation.py`：mutmut runner 专项测试
- `tests/test_build_changes_copy_sync.py`：副本同步守护测试（常规 CI 运行）
- `setup.cfg`：mutmut 配置（文件内无其他配置节）
- `.mutmut-cache`：mutmut 运行缓存（可用 `mutmut show` 复查；重跑前删除即可重新生成）
