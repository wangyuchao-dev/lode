"""异步任务、状态存储、LLM 记账的测试。

这一组不碰网络也不碰模型，全部在临时 SQLite 上跑。
"""

import os
import tempfile
import time
import unittest

from core.store import StateStore
from core.tasks import TaskRunner, task_view


class _TmpStore(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._tmp.name, "state.db")
        self.store = StateStore(self.path)

    def tearDown(self):
        self._tmp.cleanup()


class TestMigrations(_TmpStore):
    def test_migration_is_idempotent(self):
        """重复打开同一个库不能重复建表或报错 —— 每次启动都会走一遍"""
        again = StateStore(self.path)
        task = again.create_task("x", "ingest", {})
        del task
        self.assertIsNotNone(again.get_task("x"))

    def test_tables_exist(self):
        import sqlite3

        conn = sqlite3.connect(self.path)
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        for t in ("schema_version", "tasks", "llm_calls"):
            self.assertIn(t, names)


class TestTaskStore(_TmpStore):
    def test_lifecycle(self):
        self.store.create_task("t1", "ingest", {"name": "a.pdf"})
        self.assertEqual(self.store.get_task("t1")["status"], "pending")

        self.store.mark_running("t1")
        self.assertEqual(self.store.get_task("t1")["status"], "running")
        self.assertIsNotNone(self.store.get_task("t1")["started_at"])

        self.store.mark_done("t1", {"file_hash": "abc"})
        done = self.store.get_task("t1")
        self.assertEqual(done["status"], "succeeded")
        self.assertEqual(done["result"]["file_hash"], "abc")

    def test_failure_records_error(self):
        self.store.create_task("t2", "ingest", {})
        self.store.mark_failed("t2", "IngestionRejected: 扫描件")
        t = self.store.get_task("t2")
        self.assertEqual(t["status"], "failed")
        self.assertIn("扫描件", t["error"])

    def test_stale_tasks_marked_interrupted(self):
        """进程重启后，上次的 running 必须变成 interrupted，否则永远查不到结果"""
        self.store.create_task("t3", "ingest", {})
        self.store.mark_running("t3")

        # 模拟重启：新建一个 store 实例（内部会调 fail_stale_tasks）
        fresh = StateStore(self.path)
        count = fresh.fail_stale_tasks()
        self.assertEqual(count, 1)
        self.assertEqual(fresh.get_task("t3")["status"], "interrupted")

    def test_task_view_hides_payload(self):
        """接口不该把内部 payload 全吐出去"""
        self.store.create_task("t4", "ingest", {"path": "C:/secret/x.pdf"})
        view = task_view(self.store.get_task("t4"))
        self.assertNotIn("payload", view)
        self.assertEqual(view["task_id"], "t4")

    def test_list_orders_by_time_desc(self):
        for i in range(3):
            self.store.create_task(f"t{i}", "ingest", {})
            time.sleep(0.01)
        items = self.store.list_tasks(10)
        self.assertEqual(items[0]["id"], "t2")


class TestTaskRunner(_TmpStore):
    def _wait(self, runner, task_id, timeout=3.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            t = runner.get(task_id)
            if t and t["status"] in ("succeeded", "failed", "interrupted"):
                return t
            time.sleep(0.02)
        raise AssertionError(f"任务 {task_id} 未在 {timeout}s 内结束")

    def test_runs_in_background_and_records_result(self):
        runner = TaskRunner(self.store, max_workers=1)
        try:
            task_id = runner.submit("ingest", {"n": 1}, lambda p: {"doubled": p["n"] * 2})
            # 提交后立刻能查到这条记录。这里**不能**断言「一定还没结束」——
            # 任务体是个乘法，线程可能在 submit 返回前就跑完了；全量跑时机器负载
            # 不同，这条断言会间歇性失败（本地单跑通过、CI 偶发挂的就是它）。
            self.assertIn(runner.get(task_id)["status"], {"pending", "running", "succeeded"})
            done = self._wait(runner, task_id)
            self.assertEqual(done["status"], "succeeded")
            self.assertEqual(done["result"]["doubled"], 2)
        finally:
            runner.shutdown()

    def test_failure_is_recorded_not_raised(self):
        """后台任务的异常不能冒到主线程，但要落库"""
        runner = TaskRunner(self.store, max_workers=1)
        try:

            def boom(_):
                raise ValueError("坏文件")

            task_id = runner.submit("ingest", {}, boom)
            done = self._wait(runner, task_id)
            self.assertEqual(done["status"], "failed")
            self.assertIn("坏文件", done["error"])
        finally:
            runner.shutdown()

    def test_concurrent_tasks_all_finish(self):
        runner = TaskRunner(self.store, max_workers=2)
        try:
            ids = [runner.submit("ingest", {"i": i}, lambda p: {"i": p["i"]}) for i in range(6)]
            for tid in ids:
                self.assertEqual(self._wait(runner, tid)["status"], "succeeded")
        finally:
            runner.shutdown()


class TestLlmStats(_TmpStore):
    def test_aggregates_by_step(self):
        for i in range(4):
            self.store.record_llm_call(
                step="answer",
                model="m1",
                latency_ms=100 + i * 50,
                prompt_chars=500,
                output_chars=100,
            )
        self.store.record_llm_call(
            step="intent", model="m1", latency_ms=30, prompt_chars=50, output_chars=10
        )
        stats = self.store.llm_stats(days=7)

        self.assertEqual(stats["total_calls"], 5)
        self.assertEqual(stats["by_step"]["answer"]["calls"], 4)
        self.assertEqual(stats["by_step"]["answer"]["prompt_chars"], 2000)
        self.assertEqual(stats["by_step"]["intent"]["calls"], 1)
        # P95 应接近最大的那次（250ms）
        self.assertGreaterEqual(stats["by_step"]["answer"]["p95_latency_ms"], 200)

    def test_failures_counted(self):
        self.store.record_llm_call(
            step="answer", model="m", latency_ms=10, ok=False, error="timeout"
        )
        stats = self.store.llm_stats()
        self.assertEqual(stats["total_failed"], 1)

    def test_window_filter(self):
        """15 天前的调用不该出现在 7 天窗口里"""
        import sqlite3

        self.store.record_llm_call(step="answer", model="m", latency_ms=10)
        old = time.time() - 15 * 86400
        conn = sqlite3.connect(self.path)
        conn.execute("UPDATE llm_calls SET ts=?", (old,))
        conn.commit()
        conn.close()

        self.assertEqual(self.store.llm_stats(days=7)["total_calls"], 0)
        self.assertEqual(self.store.llm_stats(days=30)["total_calls"], 1)


if __name__ == "__main__":
    unittest.main()
