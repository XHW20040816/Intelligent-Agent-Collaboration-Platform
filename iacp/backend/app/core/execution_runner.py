"""后台执行投递：并发闸门 + 超时看门狗 + 强引用持有。

从 api/v1/executions.py 抽出，供"用户主动启动"和"看门狗重新投递"两条路径
共用；core 层不反向依赖 api 层。
"""
from __future__ import annotations

import asyncio

from loguru import logger

from app.config import settings
from app.core.concurrency import ConcurrencyWaitTimeout, task_gate
from app.core.execution_engine import _fail_task, execute_task
from app.core.redis_client import touch_task_heartbeat

# 强引用持有后台执行任务。asyncio 的事件循环只保留任务的弱引用，处理器返回后
# 局部变量销毁，长时间执行（Agent/LLM 调用几分钟）的任务对象可能在某个 GC
# 周期被回收，协程被静默中断——任务停在 running 直到看门狗兜底。
_background_tasks: set[asyncio.Task] = set()


async def run_execution_with_timeout(task_id: str, preclaimed: bool = False) -> None:
    """带并发入场券与超时看门狗的后台执行入口。

    并发闸门放在这一层而不是 execute_task 内部，是为了让"排队"和"执行"分开：

    - 排队时间不计入 task_timeout，否则排队久了会被执行超时直接判失败；
    - 排队期间持续续任务心跳（on_wait），否则看门狗看到"running 但没心跳"
      会把还在排队的任务当成孤儿回收成 failed。

    没有闸门时，每层子任务无上限 gather，多个任务并发就会把 DB 连接池
    排到 pool_timeout，任务以"数据库连接超时"这种无关错误失败。
    """
    gate = task_gate()
    try:
        await gate.acquire(
            timeout=settings.concurrency_wait_timeout,
            on_wait=lambda: touch_task_heartbeat(task_id),
        )
    except ConcurrencyWaitTimeout as exc:
        logger.error(f"[Execution] 任务 {task_id} 排队超时: {exc}")
        await _fail_task(task_id, f"系统繁忙：{exc}")
        return

    try:
        await asyncio.wait_for(
            execute_task(task_id, preclaimed=preclaimed), timeout=settings.task_timeout
        )
    except asyncio.TimeoutError:
        logger.error(f"[Execution] 任务 {task_id} 执行超时（>{settings.task_timeout}s），标记 failed")
        await _fail_task(task_id, f"execution timeout after {settings.task_timeout}s")
    finally:
        gate.release()


def dispatch_background(task_id: str, preclaimed: bool = False) -> asyncio.Task:
    """把任务投递到当前事件循环后台执行，并持有强引用直到结束。"""
    bg_task = asyncio.create_task(run_execution_with_timeout(task_id, preclaimed=preclaimed))
    _background_tasks.add(bg_task)

    def _on_done(t: asyncio.Task):
        # 结束后释放强引用，避免集合无限增长
        _background_tasks.discard(t)
        try:
            t.result()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"[Execution] 后台任务异常 (task_id={task_id}): {e}", exc_info=True)

    bg_task.add_done_callback(_on_done)
    return bg_task
