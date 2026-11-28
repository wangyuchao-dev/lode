"""极简指标收集：够用就好，不引第三方库。

为什么自己写：
    prometheus_client 会拉起一整套注册表与多进程模型，为了三个计数器引它
    不划算。这里只需要两类东西：计数器和直方图，输出成 Prometheus 文本格式，
    足够让 Grafana 画出 QPS、错误率、P95、缓存命中率。

暴露的指标：
    zy_http_requests_total{method,path,status}     请求数
    zy_http_request_duration_seconds{path}         耗时直方图（含 _bucket/_sum/_count）
    zy_cache_events_total{kind}                    缓存命中/未命中
    zy_retrieval_relaxed_total                     阈值降级次数（阈值定高了的信号）
    zy_ingest_rejected_total                       文档被质量门槛拒收次数
    zy_rate_limited_total                          被限流的请求数

为什么 path 要归一化：
    /api/documents/abc123 这种带 id 的路径如果原样做 label，指标基数会爆
    （每个 id 一个时间序列），Prometheus 会被打挂。所以把长 id 抹成 {id}。
"""

import re
import threading
import time
from collections import defaultdict

# 直方图分桶：覆盖「毫秒级到几分钟」，最后 +Inf 兜底
BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0)

_ID_LIKE = re.compile(r"/(?:[0-9a-f]{8,}|[0-9a-f-]{16,}|\d{4,})(?=/|$)")


def normalize_path(path: str) -> str:
    """把路径里的标识符抹掉，避免时间序列爆炸。"""
    if not path:
        return "/"
    return _ID_LIKE.sub("/{id}", path)


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: dict[tuple[str, str, str], int] = defaultdict(int)
        self._durations: dict[str, list[float]] = {}  # path -> 聚合后写入的耗时（只留统计量）
        self._dur_counts: dict[str, list[int]] = defaultdict(lambda: [0] * len(BUCKETS))
        self._dur_sum: dict[str, float] = defaultdict(float)
        self._dur_total: dict[str, int] = defaultdict(int)
        self._events: dict[str, int] = defaultdict(int)
        self.started_at = time.time()

    # ---------- 写入 ----------
    def observe_request(self, method: str, path: str, status: int, seconds: float) -> None:
        p = normalize_path(path)
        with self._lock:
            self._requests[(method, p, str(status))] += 1
            self._dur_sum[p] += seconds
            self._dur_total[p] += 1
            idx = len(BUCKETS)  # 落到 +Inf
            for i, upper in enumerate(BUCKETS):
                if seconds <= upper:
                    idx = i
                    break
            # 累积计数：bucket 是「≤ 上界」的累计，Prometheus 的约定
            for i in range(idx, len(BUCKETS)):
                self._dur_counts[p][i] += 1

    def incr(self, kind: str, n: int = 1) -> None:
        with self._lock:
            self._events[kind] += n

    # ---------- 输出 ----------
    def render(self) -> str:
        lines: list[str] = []
        with self._lock:
            requests = dict(self._requests)
            counts = {k: list(v) for k, v in self._dur_counts.items()}
            dur_sum = dict(self._dur_sum)
            dur_total = dict(self._dur_total)
            events = dict(self._events)

        # 请求数
        lines.append("# HELP zy_http_requests_total HTTP 请求总数")
        lines.append("# TYPE zy_http_requests_total counter")
        for (method, path, status), n in sorted(requests.items()):
            lines.append(
                f'zy_http_requests_total{{method="{method}",path="{path}",status="{status}"}} {n}'
            )

        # 耗时直方图
        lines.append("# HELP zy_http_request_duration_seconds 请求耗时")
        lines.append("# TYPE zy_http_request_duration_seconds histogram")
        for path in sorted(counts):
            for i, upper in enumerate(BUCKETS):
                lines.append(
                    f'zy_http_request_duration_seconds_bucket{{path="{path}",le="{upper}"}} '
                    f"{counts[path][i]}"
                )
            lines.append(
                f'zy_http_request_duration_seconds_bucket{{path="{path}",le="+Inf"}} '
                f"{dur_total.get(path, 0)}"
            )
            lines.append(
                f'zy_http_request_duration_seconds_sum{{path="{path}"}} {dur_sum.get(path, 0.0):.6f}'
            )
            lines.append(
                f'zy_http_request_duration_seconds_count{{path="{path}"}} {dur_total.get(path, 0)}'
            )

        # 业务事件
        lines.append(
            "# HELP zy_events_total 业务事件计数（cache_hit / cache_miss / relaxed / ingest_rejected / rate_limited）"
        )
        lines.append("# TYPE zy_events_total counter")
        for kind, n in sorted(events.items()):
            lines.append(f'zy_events_total{{kind="{kind}"}} {n}')

        # 进程运行时长：用来区分「重启过」和「一直没流量」
        lines.append("# HELP zy_uptime_seconds 进程运行秒数")
        lines.append("# TYPE zy_uptime_seconds gauge")
        lines.append(f"zy_uptime_seconds {time.time() - self.started_at:.1f}")

        return "\n".join(lines) + "\n"


# 全局单例：中间件与业务代码共用一份
metrics = Metrics()


class MetricsMiddleware:
    """纯 ASGI 中间件，记录每个请求的耗时与状态码。"""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        path = scope.get("path", "")
        if path == "/metrics":  # 抓取本身不计入，否则会污染统计
            return await self.app(scope, receive, send)

        method = scope.get("method", "GET")
        start = time.perf_counter()
        status = {"code": 500}

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            metrics.observe_request(method, path, status["code"], time.perf_counter() - start)
