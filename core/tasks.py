"""异步任务：把「建库」这类几十秒的活从 HTTP 请求里摘出来。

为什么必须改：
    现在 POST /api/documents 是同步的 —— 上传一份 50 页 PDF，要算 hash、清洗、
    切分、调 embedding（几十次网络往返）、写向量库，实测 20–60 秒。
    这带来三个生产问题：
      · 反向代理默认 60 秒超时，nginx 会先返回 504，用户看到的是「上传失败」，
        但后台其实已经把库建好了 —— 最坏的一种失败：结果是对的，用户以为错了；
      · 浏览器/网关断开后，请求被取消，已花的 embedding 费用白付；
      · 建库是 CPU + IO 混合，同步执行期间占着一个线程池线程，拖慢同时段的问答。

    业界做法一致：RAGFlow 把建库拆成独立的 Ingestor 服务，Dify 丢给 Celery worker，
    接口只返回任务 id。这里用线程池 + SQLite 任务表做轻量版 ——
    单实例够用，接口形态与 Celery 版一致，将来换队列不用改调用方。

为什么用线程池而不是 asyncio：
    建库链路里全是同步阻塞调用（PyMuPDF、DashScope SDK、Chroma），
    asyncio 里跑反而要到处 run_in_executor。线程池是这里最直的选择。

并发度：
    默认 2。建库是重活，开到 8 只会让 embedding 接口限流、让问答线程饿死。
"""

import logging
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from core.metrics import metrics
from core.store import StateStore, get_store

log = logging.getLogger("core.tasks")


class TaskRunner:
    def __init__(self, store: StateStore | None = None, max_workers: int = 2) -> None:
        self._store = store or get_store()
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="zy-task")
        self._lock = threading.Lock()
        # 上次进程留下的 pending/running 永远不会完成，启动时先标记掉
        stale = self._store.fail_stale_tasks()
        if stale:
            log.warning("有 %d 个任务因上次进程退出而中断，已标记为 interrupted", stale)

    def submit(self, kind: str, payload: dict, fn: Callable[[dict], dict]) -> str:
        """提交任务，立刻返回 task_id。fn 的返回值会存成 result。"""
        task_id = uuid.uuid4().hex[:16]
        self._store.create_task(task_id, kind, payload)
        self._pool.submit(self._run, task_id, fn, payload)
        log.info("任务已提交 id=%s kind=%s", task_id, kind)
        return task_id

    def _run(self, task_id: str, fn: Callable[[dict], dict], payload: dict) -> None:
        self._store.mark_running(task_id)
        try:
            result = fn(payload)
            self._store.mark_done(task_id, result)
            metrics.incr("task_succeeded")
            log.info("任务完成 id=%s", task_id)
        except Exception as exc:  # 任何异常都要落库，否则用户只能看到「运行中」
            self._store.mark_failed(task_id, f"{type(exc).__name__}: {exc}")
            metrics.incr("task_failed")
            log.exception("任务失败 id=%s", task_id)

    def get(self, task_id: str) -> dict | None:
        return self._store.get_task(task_id)

    def list(self, limit: int = 20) -> list[dict]:
        return self._store.list_tasks(limit)

    def shutdown(self, wait: bool = False) -> None:
        self._pool.shutdown(wait=wait)


_runner: TaskRunner | None = None
_runner_lock = threading.Lock()


def get_runner() -> TaskRunner:
    global _runner
    if _runner is None:
        with _runner_lock:
            if _runner is None:
                _runner = TaskRunner()
    return _runner


def reset_runner(store: StateStore | None = None) -> TaskRunner:
    """测试用：换一个 store 重建执行器。"""
    global _runner
    if _runner is not None:
        _runner.shutdown(wait=False)
    _runner = TaskRunner(store)
    return _runner


def task_view(task: dict | None) -> dict[str, Any]:
    """给接口用的任务视图：不暴露 payload 里的内部结构，只给状态与结果。"""
    if not task:
        return {}
    out = {
        "task_id": task["id"],
        "kind": task["kind"],
        "status": task["status"],
        "created_at": task["created_at"],
        "finished_at": task["finished_at"],
    }
    if task["status"] == "succeeded":
        out["result"] = task["result"]
    elif task["status"] == "failed":
        out["error"] = task["error"]
    elif task["status"] == "interrupted":
        out["error"] = task["error"] or "进程重启，任务中断"
    return out
