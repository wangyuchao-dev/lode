"""Agent.chat 的降级兜底：模型挂了以后，调用方拿到什么。

为什么单独测：
    降级话术原来只写在 `api/routes/chat.py`，`Agent.chat` 让异常直接冒出去。
    评测、脚本走的都是 Agent，于是「降级能力只对浏览器生效」——
    故障注入那一维跑了两次，两次都测不到这件事。

这段兜底没有单测的话，下次重构很容易又被挪回路由层，
而挪回去不会有任何测试变红：HTTP 那条路的用例照样过。
"""

import contextlib
import io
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
    """不走 `__init__`：那里会建 ChatTongyi，单测不该碰模型客户端。"""
    ag = object.__new__(orch.Agent)
    ag._config = SimpleNamespace(history_limit=5)
    ag._memories = {}
    return ag


class TestChatDegrade(unittest.TestCase):
    def _call(self, ag: "orch.Agent") -> dict:
        # span 打成 nullcontext：不配 tracer 时它本来就返回 None，
        # 但走真实 tracing 会去读全局 provider，单测里没必要。
        # `_content_attr` 的返回值是 span 的关键字参数，patch 掉省得造 config。
        with (
            mock.patch.object(orch, "span", lambda *a, **k: contextlib.nullcontext(None)),
            mock.patch.object(orch, "_content_attr", lambda *a, **k: {}),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            return ag.chat("s1", "问题")

    def test_prepare_failure_returns_degraded_answer(self):
        """检索/改写就挂了：给降级话术，而不是把异常抛给评测和脚本。"""
        ag = _agent()
        ag.prepare = mock.Mock(side_effect=RuntimeError("model 500"))

        out = self._call(ag)

        self.assertEqual(out["answer"], orch.DEGRADED_ANSWER)
        self.assertEqual(out["route"], "error")
        self.assertEqual(out["evidence"], [])

    def test_generation_failure_keeps_evidence(self):
        """检索成功、生成挂了：证据必须留着。

        丢掉它会让评测里的 recall 变成 0，失败清单只写「答案不达标」，
        看不出到底是「检索没找到」还是「模型没答出来」。
        """
        ag = _agent()
        ag.prepare = mock.Mock(
            return_value={
                "kind": "stream",
                "route": "rag",
                "context": "上下文",
                "evidence": [{"doc": "考勤制度", "page": 2}],
                "intent": "query",
                "confidence": 0.8,
                "search_query": "年假",
                "relaxed": False,
            }
        )
        ag._get_memory = mock.Mock(return_value=mock.Mock(build_context=lambda n: []))
        ag._rag = mock.Mock()
        ag._rag.generate_answer.side_effect = TimeoutError("read timeout")

        out = self._call(ag)

        self.assertEqual(out["answer"], orch.DEGRADED_ANSWER)
        self.assertEqual(len(out["evidence"]), 1)
        self.assertEqual(out["evidence"][0]["doc"], "考勤制度")

    def test_degrade_does_not_write_memory(self):
        """失败的一问答进历史，下一轮改写会把它当上下文，越改越偏。"""
        ag = _agent()
        ag.prepare = mock.Mock(side_effect=RuntimeError("boom"))
        ag._remember = mock.Mock()

        self._call(ag)

        ag._remember.assert_not_called()


if __name__ == "__main__":
    unittest.main()
