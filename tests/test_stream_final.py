"""流式终稿测试：SSE 可以边生成边显示，但 done 必须是校验后的最终稿。"""

import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import agent.orchestrator as orch  # noqa: E402


def _agent() -> "orch.Agent":
    ag = object.__new__(orch.Agent)
    ag._config = SimpleNamespace(history_limit=6)
    ag._memories = {}
    plan = {
        "kind": "stream",
        "route": "rag",
        "intent": "query",
        "confidence": 0.9,
        "evidence": [SimpleNamespace(content="文档写 5 分钟。", source="a.pdf", page=0, score=0.9)],
        "context": "文档写 5 分钟。",
        "search_query": "多久",
    }
    ag.prepare = mock.Mock(return_value=plan)
    ag._get_memory = mock.Mock(return_value=mock.Mock())
    ag._stream_chain = mock.Mock(return_value=iter(["文档写 15 分钟。"]))
    ag._rag = mock.Mock()
    ag._rag.verify.return_value = (
        "文档写 5 分钟。",
        {"action": "block", "violations": [{"kind": "number", "detail": "15 分钟"}]},
    )
    ag._remember = mock.Mock()
    return ag


class TestStreamFinal(unittest.TestCase):
    def test_done_answer_and_memory_use_verified_final(self):
        ag = _agent()

        events = list(ag.chat_stream("s1", "多久"))
        done = [e for e in events if e.get("event") == "done"][-1]

        # 中途仍可以流式展示预览，但完成事件与记忆必须使用校验后的终稿。
        self.assertEqual(done["answer"], "文档写 5 分钟。")
        self.assertTrue(done["replaced"])
        self.assertEqual(done["postcheck"]["action"], "block")
        ag._remember.assert_called_once_with("s1", "多久", "文档写 5 分钟。")
        self.assertIn({"event": "delta", "text": "文档写 15 分钟。"}, events)

    def test_verify_not_called_for_fixed_or_non_rag_answers(self):
        ag = _agent()
        ag.prepare.return_value = {
            "kind": "answer",
            "route": "rag",
            "intent": "query",
            "confidence": 0.9,
            "evidence": [],
            "context": "",
            "search_query": "多久",
            "answer": "未找到相关资料。",
        }

        events = list(ag.chat_stream("s1", "多久"))
        done = [e for e in events if e.get("event") == "done"][-1]

        ag._rag.verify.assert_not_called()
        self.assertEqual(done["answer"], "未找到相关资料。")
        self.assertFalse(done["replaced"])
        ag._remember.assert_called_once_with("s1", "多久", "未找到相关资料。")


if __name__ == "__main__":
    unittest.main()
