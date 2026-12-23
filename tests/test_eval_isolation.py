"""评测隔离回归：每批独立记忆库，首轮前为空，后续轮只看到本题前文。"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "eval") not in sys.path:
    sys.path.insert(0, str(ROOT / "eval"))

import runner as eval_runner  # noqa: E402

import agent.persistence as persistence  # noqa: E402


class TestMemoryPreflight(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp()
        self._db = persistence.set_db_path(os.path.join(self._tmp, "memory.db"))

    def tearDown(self):
        persistence.set_db_path(None)
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_first_turn_rejects_existing_memory(self):
        session = "eval-test-existing-case-0"
        key = eval_runner.memory_key(session)
        persistence.db().append_message(key, "human", "旧批次问题")
        with self.assertRaises(RuntimeError):
            eval_runner.check_first_turn_clean(persistence, session)

    def test_first_turn_accepts_empty_session(self):
        session = "eval-test-fresh-case-0"
        self.assertIsNone(eval_runner.check_first_turn_clean(persistence, session))

    def test_prior_turns_accept_only_this_case_prefix(self):
        session = "eval-test-dynamic-case-0"
        questions = ["第一问", "第二问"]
        eval_runner.check_first_turn_clean(persistence, session)
        key = eval_runner.memory_key(session)
        persistence.db().append_message(key, "human", questions[0])
        persistence.db().append_message(key, "ai", "第一答")
        eval_runner.check_prior_turns_only(persistence, session, questions, turn=1)

    def test_prior_turns_reject_foreign_history(self):
        session = "eval-test-foreign-case-0"
        key = eval_runner.memory_key(session)
        persistence.db().append_message(key, "human", "别的题")
        persistence.db().append_message(key, "ai", "别的答")
        with self.assertRaises(RuntimeError):
            eval_runner.check_prior_turns_only(
                persistence, session, ["本题第一问", "本题第二问"], turn=1
            )


class _FakeLiveAdapter:
    """不调 API；只模拟 Agent 把每一轮写入当前记忆库。"""

    injects_fault = False

    def __init__(self, document_hash=None, bind_mode="expected", variant="hybrid-v1"):
        self.bind_mode = bind_mode
        self.variant = variant
        self._mock = eval_runner.MockAdapter("hybrid-v1")

    def ask(self, case, turn=0, session="", run=0):
        rec = self._mock.ask(case, turn=turn, session=session, run=run)
        questions = [case["question"], *case.get("follow_ups", [])]
        persistence.db().append_message(eval_runner.memory_key(session), "human", questions[turn])
        persistence.db().append_message(eval_runner.memory_key(session), "ai", rec["answer"])
        return rec


class TestLiveAdapterVariant(unittest.TestCase):
    def test_vector_baseline_sets_explicit_vector_mode(self):
        import adapters

        with mock.patch("agent.orchestrator.Agent") as agent_cls:
            adapter = adapters.LiveAdapter(variant="vector-baseline")
            adapter._ensure()
        cfg = agent_cls.call_args.args[0]
        self.assertEqual(cfg.retrieval_mode, "vector")
        self.assertEqual(cfg.dense_weight, 1.0)
        self.assertEqual(cfg.bm25_weight, 0.0)

    def test_default_live_variant_stays_hybrid(self):
        import adapters

        with mock.patch("agent.orchestrator.Agent") as agent_cls:
            adapter = adapters.LiveAdapter()
            adapter._ensure()
        cfg = agent_cls.call_args.args[0]
        self.assertEqual(cfg.retrieval_mode, "hybrid")


class TestRunnerIsolation(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp()
        self._old_argv = list(sys.argv)
        self._old_live = eval_runner.LiveAdapter
        self._db = persistence.set_db_path(os.path.join(self._tmp, "memory.db"))

    def tearDown(self):
        sys.argv = self._old_argv
        eval_runner.LiveAdapter = self._old_live
        persistence.set_db_path(None)
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_runner_uses_batch_sessions_and_fresh_memory(self):
        out_dir = Path(self._tmp) / "out"
        memory_db = Path(self._tmp) / "eval-memory.sqlite"
        sys.argv = [
            str(ROOT / "eval" / "runner.py"),
            "--suite",
            "dynamic",
            "--split",
            "dev",
            "--adapter",
            "live",
            "--variant",
            "vector-baseline",
            "--bind-mode",
            "all",
            "--batch-id",
            "iso-test",
            "--memory-db",
            str(memory_db),
            "--out",
            str(out_dir),
        ]
        eval_runner.LiveAdapter = _FakeLiveAdapter

        eval_runner.main()

        files = list(out_dir.glob("*.json"))
        self.assertEqual(len(files), 1)
        payload = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual(payload["eval_batch_id"], "iso-test")
        self.assertEqual(payload["memory_isolation"]["mode"], "per-run-sqlite")
        dataset_fp = payload["dataset_fingerprint"]
        self.assertEqual(sum(dataset_fp["counts"].values()), 230)
        self.assertEqual(dataset_fp["counts"]["qa_dynamic.jsonl"], 35)
        self.assertEqual(len(dataset_fp["sha256"]), 16)
        self.assertTrue(memory_db.exists())
        self.assertEqual(payload["memory_isolation"]["first_turn_checks"], len(payload["records"]))
        self.assertGreater(payload["memory_isolation"]["prefix_checks"], 0)
        prefix = "eval-iso-test-vector-baseline-all-"
        self.assertTrue(all(r["eval_session"].startswith(prefix) for r in payload["records"]))
        self.assertEqual(payload["memory_isolation"]["failures"], 0)
        # 多轮记录要保留全部轮次问答；E4 盲标不再只看到首问+末答。
        self.assertTrue(all(len(r["turns"]) >= 2 for r in payload["records"]))
        for record in payload["records"]:
            self.assertEqual(record["turns"][-1]["question"], record["question"])
            self.assertEqual(record["turns"][-1]["answer"], record["answer"])


if __name__ == "__main__":
    unittest.main()
