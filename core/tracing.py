"""轻量链路追踪：一次问答一个 trace，每个环节一个 span。

为什么要有它 —— 和现有的两个观测手段分工不同：

    core/metrics.py     整体计数器：请求数、状态码、缓存命中、降级次数。
                        回答「这段时间整体怎么样」，回答不了「这一次慢在哪」。
    core/llm_trace.py   模型调用账本：intent / rewrite / answer 三条 SQL 记录。
                        能看单步耗时，但没有 trace_id，多轮之间串不起来，
                        更看不到检索内部（召回、融合、精排、装配）的分段。

    用户说「这次怎么这么慢」，前两者只能翻日志按时间戳手工拼。这里补的就是这一段：
    一个 trace_id 贯穿整条链路，每段一个 span 带耗时与属性，导出到控制台或 OTLP，
    接 Jaeger / Tempo / Langfuse 都能看。

为什么默认关闭：

    追踪要占内存、要导出。单机演示不需要，线上才开（ENABLE_TRACING=true）。
    关闭时 span() 直接走 no-op 分支，不构造任何 OTel 对象 —— 开销接近零。

为什么自己包一层：

    ① 关闭时要真零成本，OTel 的 no-op tracer 仍会建对象；
    ② 属性名统一带 zy. 前缀，不同人写的埋点不会各叫各的；
    ③ 调用方不用记住 OTel 的 API 细节。
"""

from __future__ import annotations

import logging
from contextlib import contextmanager

log = logging.getLogger("core.tracing")

_enabled = False
_tracer = None


def init_tracing(config) -> bool:
    """初始化追踪，返回是否真的启用了。

    导出方式：
      console —— 打到 stderr，本地开发看链路用，不需要 collector；
      otlp    —— 发到 OTLP HTTP 端点（:4318），接 Jaeger/Tempo/Langfuse；
      none    —— 只建 provider 不导出，用于测试里挂内存 exporter。
    """
    global _enabled, _tracer

    if not getattr(config, "enable_tracing", False):
        _enabled = False
        _tracer = None
        return False

    try:
        from opentelemetry import trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter

        provider = TracerProvider(
            resource=Resource.create(
                {"service.name": getattr(config, "otel_service_name", "zhiyuan")}
            )
        )

        kind = (getattr(config, "otel_exporter", "console") or "console").lower()
        if kind == "console":
            provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
        elif kind == "otlp":
            try:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                    OTLPSpanExporter,
                )
            except ImportError:
                # 没装 OTLP exporter 时不要静默降级成「追踪开着但什么也没有」，
                # 那种情况下线上会以为接了链路，实际一条都没有。
                log.error(
                    "ENABLE_TRACING=1 且 OTEL_EXPORTER=otlp，但缺 opentelemetry-exporter-otlp-proto-http"
                )
                raise
            provider.add_span_processor(
                BatchSpanProcessor(
                    OTLPSpanExporter(
                        endpoint=getattr(config, "otel_endpoint", "http://127.0.0.1:4318/v1/traces")
                    )
                )
            )
        elif kind != "none":
            log.warning("未知的 OTEL_EXPORTER=%s，按 console 处理", kind)
            provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))

        trace.set_tracer_provider(provider)
        _tracer = trace.get_tracer("zhiyuan")
        _enabled = True
        log.info("链路追踪已启用 exporter=%s", kind)
        return True
    except Exception as e:  # 追踪坏掉不能拖垮主流程
        log.warning("链路追踪初始化失败，降级为关闭：%s", e)
        _enabled = False
        _tracer = None
        return False


def enabled() -> bool:
    return _enabled


@contextmanager
def span(name: str, **attrs):
    """开一个 span；追踪关闭时是纯 no-op。

    用法：
        with span("rerank", **{"zy.candidates": 8}) as sp:
            ...

    异常会被记录到 span 上并继续抛出 —— 追踪要留下证据，但不能吞掉错误。
    """
    if not _enabled or _tracer is None:
        yield None
        return

    with _tracer.start_as_current_span(name) as sp:
        for k, v in attrs.items():
            if v is not None:
                sp.set_attribute(k, v)
        try:
            yield sp
        except Exception as e:
            try:
                from opentelemetry.trace import Status, StatusCode

                sp.record_exception(e)
                sp.set_status(Status(StatusCode.ERROR, str(e)[:200]))
            except Exception:  # 记录失败也不能影响原异常抛出
                pass
            raise


def current_trace_id() -> str:
    """当前 trace 的 id（32 位十六进制）；未启用时返回空串。

    用来把日志行和 trace 关联起来：日志里有 trace_id，才能在追踪面板里定位。
    """
    if not _enabled:
        return ""
    try:
        from opentelemetry import trace

        ctx = trace.get_current_span().get_span_context()
        return format(ctx.trace_id, "032x") if ctx and ctx.trace_id else ""
    except Exception:
        return ""
