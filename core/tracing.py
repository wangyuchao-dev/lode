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

import json
import logging
import os
import threading
from contextlib import contextmanager
from datetime import UTC, datetime

log = logging.getLogger("core.tracing")

_enabled = False
_tracer = None


def _iso(ns: int) -> str:
    """纳秒时间戳 → ISO8601（与 ConsoleSpanExporter 的写法一致，前端解析器不用分两套）。"""
    return datetime.fromtimestamp(ns / 1e9, tz=UTC).isoformat().replace("+00:00", "Z")


class JsonlFileExporter:
    """把 span 追加写进 JSONL，一行一个。

    为什么不用 Jaeger/Phoenix：那些要起容器，演示和排障时「先起个后端」这一步
    足够劝退所有人。落成一行 JSON 的成本几乎为零，`/api/traces` 直接读尾部返回，
    页面轮询一下就是实时的链路视图；真要接 Phoenix，把 exporter 换成 otlp 即可，
    埋点代码一个字都不用动。

    文件超过 max_bytes 就整体轮转（旧的留一份 .1），避免长期运行把磁盘写满。
    """

    def __init__(self, path: str, max_bytes: int = 8 * 1024 * 1024) -> None:
        self._path = path
        self._max = max_bytes
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)

    def _to_record(self, span) -> dict:
        ctx = span.context
        parent = span.parent
        attrs = {}
        for k, v in (span.attributes or {}).items():
            # 只保留 JSON 能表示的类型，tuple 之类转成 list
            attrs[k] = list(v) if isinstance(v, (tuple, set)) else v
        return {
            "name": span.name,
            "context": {
                "trace_id": f"0x{ctx.trace_id:032x}",
                "span_id": f"0x{ctx.span_id:016x}",
            },
            "parent_id": f"0x{parent.span_id:016x}" if parent else None,
            "start_time": _iso(span.start_time),
            "end_time": _iso(span.end_time),
            "attributes": attrs,
            "status": {"status_code": str(getattr(span.status, "status_code", "")).split(".")[-1]},
        }

    def export(self, spans) -> None:
        lines = []
        for s in spans:
            try:
                lines.append(json.dumps(self._to_record(s), ensure_ascii=False))
            except Exception as e:  # 单条序列化失败不能拖垮整批
                log.warning("span 序列化失败：%s", e)
        if not lines:
            return
        with self._lock:
            try:
                if os.path.exists(self._path) and os.path.getsize(self._path) > self._max:
                    backup = self._path + ".1"
                    if os.path.exists(backup):
                        os.remove(backup)
                    os.replace(self._path, backup)
                with open(self._path, "a", encoding="utf-8") as fh:
                    fh.write("\n".join(lines) + "\n")
            except Exception as e:
                log.warning("span 落盘失败：%s", e)

    def shutdown(self) -> None:
        return None

    def force_flush(self, timeout_millis: int = 0) -> bool:
        return True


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
                {
                    "service.name": getattr(config, "otel_service_name", "lode"),
                    # OpenInference 的资源属性：Phoenix / Langfuse 按它给 trace 分组。
                    # 不设的话所有 trace 会落进 default 项目，多环境时就分不清了。
                    "openinference.project.name": getattr(config, "otel_service_name", "lode"),
                }
            )
        )

        kind = (getattr(config, "otel_exporter", "console") or "console").lower()
        if kind == "console":
            provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
        elif kind == "file":
            # SimpleSpanProcessor：span 一结束就同步写一行，页面立刻能查到。
            # 一次问答最多 5 个 span（chat + retrieve 四段；命中缓存时只有 chat）、
            # 每条 <1ms，这点开销换「打开页面就有」值得。
            from opentelemetry.sdk.trace.export import SimpleSpanProcessor

            path = getattr(config, "otel_trace_file", "") or os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                "runtime",
                "traces.jsonl",
            )
            provider.add_span_processor(SimpleSpanProcessor(JsonlFileExporter(path)))
            log.info("链路追踪写入 %s", path)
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
        _tracer = trace.get_tracer("lode")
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


def _flatten(prefix: str, value, out: dict) -> None:
    """把嵌套 dict/list 压成 OpenInference 的扁平属性名。

    规范要求列表用零基索引展开：retrieval.documents.0.document.id，
    不能直接塞 list[dict] —— OTel 的属性值只接受标量或标量数组。
    """
    if isinstance(value, dict):
        for k, v in value.items():
            _flatten(f"{prefix}.{k}", v, out)
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            _flatten(f"{prefix}.{i}", v, out)
    elif value is not None:
        out[prefix] = value


@contextmanager
def span(name: str, *, kind: str | None = None, **attrs):
    """开一个 span；追踪关闭时是纯 no-op。

    kind 取 OpenInference 的 span kind：CHAIN / RETRIEVER / RERANKER /
    EMBEDDING / LLM / TOOL / AGENT。Phoenix、Langfuse 都按这个值决定
    怎么渲染 —— 给了 RETRIEVER，它就把 retrieval.documents 显示成文档列表；
    不给，就只是一坨 attribute。

    用法：
        with span("retrieve.recall", kind="RETRIEVER", **{
            "retrieval": {"documents": [{"document": {"id": "doc-1", "score": 0.86}}]},
        }) as sp:
            ...

    异常会被记录到 span 上并继续抛出 —— 追踪要留下证据，但不能吞掉错误。
    """
    if not _enabled or _tracer is None:
        yield None
        return

    with _tracer.start_as_current_span(name) as sp:
        if kind:
            sp.set_attribute("openinference.span.kind", kind)
        flat: dict = {}
        for k, v in attrs.items():
            _flatten(k, v, flat)
        for k, v in flat.items():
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
