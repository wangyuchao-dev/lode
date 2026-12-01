"""链路追踪的回归测试：开关行为、span 结构、异常记录。

测的是「埋点基础设施」本身，不是「有没有埋点」——
后者靠代码审查，前者必须自动化：追踪关着时如果还在建对象，
就等于给每次请求加了看不见的成本；开着时如果 span 挂错父子关系，
面板上看到的链路就是假的，比没有更误导。
"""

import unittest

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import core.tracing as tracing


class _TracerCase(unittest.TestCase):
    """把 core.tracing 的全局状态换成内存导出器，测完还原。"""

    def setUp(self):
        self._orig_enabled = tracing._enabled
        self._orig_tracer = tracing._tracer
        self.exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        tracing._tracer = provider.get_tracer("test")
        tracing._enabled = True

    def tearDown(self):
        tracing._enabled = self._orig_enabled
        tracing._tracer = self._orig_tracer

    def names(self) -> list[str]:
        return [s.name for s in self.exporter.get_finished_spans()]


class TestSpanBehaviour(_TracerCase):
    def test_span_name_and_attributes(self):
        with tracing.span("retrieve.rerank", **{"zy.candidates": 8}):
            pass

        spans = self.exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0].name, "retrieve.rerank")
        self.assertEqual(spans[0].attributes["zy.candidates"], 8)

    def test_none_attributes_are_skipped(self):
        """属性传 None 时不要写进 span —— OTel 不接受 None，会直接抛错"""
        with tracing.span("x", **{"zy.a": 1, "zy.b": None}) as sp:
            pass
        attrs = self.exporter.get_finished_spans()[0].attributes
        self.assertIn("zy.a", attrs)
        self.assertNotIn("zy.b", attrs)
        self.assertIsNotNone(sp)

    def test_nested_spans_share_trace_and_keep_parent(self):
        """父子关系是链路面板的全部价值：挂错了，看到的流程就是假的"""
        with tracing.span("retrieve"):
            with tracing.span("retrieve.recall"):
                pass
            with tracing.span("retrieve.rerank"):
                pass

        spans = {s.name: s for s in self.exporter.get_finished_spans()}
        parent = spans["retrieve"]
        self.assertEqual(parent.parent, None, "根 span 不该有父")
        for child in ("retrieve.recall", "retrieve.rerank"):
            self.assertEqual(spans[child].parent.span_id, parent.context.span_id)
            self.assertEqual(spans[child].context.trace_id, parent.context.trace_id)

    def test_exception_is_recorded_and_reraised(self):
        """追踪要留证据，但不能吞掉异常"""
        with self.assertRaises(ValueError):
            with tracing.span("boom"):
                raise ValueError("模型超时")

        sp = self.exporter.get_finished_spans()[0]
        self.assertEqual(sp.status.status_code.name, "ERROR")
        events = [e.name for e in sp.events]
        self.assertIn("exception", events)

    def test_current_trace_id_available_inside_span(self):
        with tracing.span("x") as sp:
            tid = tracing.current_trace_id()
        self.assertEqual(len(tid), 32)
        self.assertEqual(tid, format(sp.get_span_context().trace_id, "032x"))


class TestDisabledCostsNothing(unittest.TestCase):
    """关闭时必须是纯 no-op：不建 span、不碰 OTel、yield None"""

    def setUp(self):
        self._orig = (tracing._enabled, tracing._tracer)
        tracing._enabled = False
        tracing._tracer = None

    def tearDown(self):
        tracing._enabled, tracing._tracer = self._orig

    def test_span_yields_none(self):
        with tracing.span("x", **{"zy.a": 1}) as sp:
            self.assertIsNone(sp)

    def test_trace_id_empty(self):
        self.assertEqual(tracing.current_trace_id(), "")

    def test_exception_still_propagates(self):
        """关闭追踪时异常照常抛，不能被 no-op 分支吃掉"""
        with self.assertRaises(ValueError):
            with tracing.span("x"):
                raise ValueError("still raises")


class TestInitRespectsConfig(unittest.TestCase):
    def setUp(self):
        self._orig = (tracing._enabled, tracing._tracer)

    def tearDown(self):
        tracing._enabled, tracing._tracer = self._orig

    def test_default_off(self):
        class Cfg:
            enable_tracing = False

        self.assertFalse(tracing.init_tracing(Cfg()))
        self.assertFalse(tracing.enabled())

    def test_bad_exporter_downgrades_to_console(self):
        """写错的导出方式要能降级，不能让服务起不来"""

        class Cfg:
            enable_tracing = True
            otel_exporter = "不存在的导出器"
            otel_service_name = "test"

        self.assertTrue(tracing.init_tracing(Cfg()))
        self.assertTrue(tracing.enabled())


if __name__ == "__main__":
    unittest.main()
