"""限流：按客户端分桶的令牌桶。

为什么需要：
    /api/chat 每调一次就是一次模型调用，一次几厘到几分钱。没有限流时，
    一个循环脚本能在十分钟内把一整天的额度刷完。这类事故在生产上很常见，
    而且往往不是攻击，是某个同事写了个 for 循环。

为什么选令牌桶而不是固定窗口：
    固定窗口在窗口边界会放过两倍流量（59 秒来 60 次，60 秒再来 60 次）。
    令牌桶允许突发（桶容量）但同时约束长期速率（补充速率），更接近真实流量。

实现约束：
    · 单进程内存计数。多副本时每个副本各限各的，总速率约等于 副本数 × 限值。
      要全局精确限流得上 Redis（INCR + EXPIRE 或 Lua），这里留了扩展点。
    · 桶按「API Key 优先，其次 IP」分。同一台机器多个用户、同一用户多个 IP
      都能被区分开。
    · 桶数量上限保护：超过 MAX_BUCKETS 时清掉最久未用的，防止被打爆内存。
"""

import logging
import threading
import time

log = logging.getLogger("api.ratelimit")

MAX_BUCKETS = 10000  # 防止扫描器用海量 IP 把内存打爆
STALE_SECONDS = 600  # 10 分钟没访问过的桶直接回收


class _Bucket:
    __slots__ = ("tokens", "last_seen")

    def __init__(self, tokens: float, now: float) -> None:
        self.tokens = tokens
        self.last_seen = now


class TokenBucketLimiter:
    """按每分钟上限换算成「每秒补充 rate/60 个令牌」。"""

    def __init__(self, per_minute: int, burst: int | None = None) -> None:
        self.per_minute = max(0, per_minute)
        self.rate = self.per_minute / 60.0
        # 桶容量默认等于每分钟上限：允许一次突发用满一分钟的量
        self.capacity = float(burst if burst is not None else max(1, self.per_minute))
        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.per_minute > 0

    def allow(self, key: str, cost: float = 1.0) -> tuple[bool, float]:
        """尝试消费一个令牌。返回 (是否放行, 建议重试秒数)。"""
        if not self.enabled:
            return True, 0.0

        now = time.monotonic()
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= MAX_BUCKETS:
                    self._evict(now)
                bucket = _Bucket(self.capacity, now)
                self._buckets[key] = bucket
            else:
                # 按流逝时间补令牌，上限不超过容量
                elapsed = now - bucket.last_seen
                bucket.tokens = min(self.capacity, bucket.tokens + elapsed * self.rate)
                bucket.last_seen = now

            if bucket.tokens >= cost:
                bucket.tokens -= cost
                return True, 0.0

            # 缺多少令牌，就等多少时间
            missing = cost - bucket.tokens
            retry_after = missing / self.rate if self.rate > 0 else 60.0
            return False, max(1.0, retry_after)

    def _evict(self, now: float) -> None:
        """清掉长期不活跃的桶；如果还是太多，清最旧的一半。"""
        stale = [k for k, b in self._buckets.items() if now - b.last_seen > STALE_SECONDS]
        for k in stale:
            del self._buckets[k]
        if len(self._buckets) >= MAX_BUCKETS:
            ordered = sorted(self._buckets.items(), key=lambda kv: kv[1].last_seen)
            for k, _ in ordered[: len(ordered) // 2]:
                del self._buckets[k]
            log.warning("限流桶数量达到上限，已回收一半（当前 %d）", len(self._buckets))

    def stats(self) -> dict:
        with self._lock:
            return {"buckets": len(self._buckets), "per_minute": self.per_minute}


class RateLimitMiddleware:
    """纯 ASGI 中间件。超出限额返回 429 并带 Retry-After。

    只对业务路径限流：/api/health 这类探活不限，
    否则容器编排的探针会被自己限掉，导致误判不健康而重启。
    """

    UNLIMITED_PREFIXES = ("/api/health", "/api/ready", "/api/version", "/metrics", "/docs")

    def __init__(self, app, limiter: TokenBucketLimiter) -> None:
        self.app = app
        self.limiter = limiter

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not self.limiter.enabled:
            return await self.app(scope, receive, send)

        path = scope.get("path", "")
        if not path.startswith("/api/") or path.startswith(self.UNLIMITED_PREFIXES):
            return await self.app(scope, receive, send)

        headers = dict(scope.get("headers") or [])
        client_key = self._client_id(scope, headers)

        # 聊天接口更贵：一次问答要跑检索 + 生成，按 3 个令牌计
        cost = 3.0 if path.rstrip("/").endswith("/chat") else 1.0

        allowed, retry_after = self.limiter.allow(client_key, cost)
        if allowed:
            return await self.app(scope, receive, send)

        from core.metrics import metrics

        metrics.incr("rate_limited")
        log.warning("限流触发 path=%s client=%s（%.1fs 后重试）", path, client_key, retry_after)
        await self._reject(send, headers, retry_after)

    @staticmethod
    def _client_id(scope, headers: dict) -> str:
        """优先用 API Key 区分（同一出口 IP 的不同调用方），否则用 IP。"""
        auth = (headers.get(b"authorization") or b"").decode("latin-1").strip()
        if auth.lower().startswith("bearer "):
            return "key:" + auth[7:].strip()[:16]
        api_key = (headers.get(b"x-api-key") or b"").decode("latin-1").strip()
        if api_key:
            return "key:" + api_key[:16]
        client = scope.get("client") or ("unknown", 0)
        return "ip:" + str(client[0])

    @staticmethod
    async def _reject(send, headers: dict, retry_after: float) -> None:
        import json

        body = json.dumps(
            {
                "detail": "请求过于频繁，请稍后再试",
                "retry_after_seconds": round(retry_after, 1),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        rid = headers.get(b"x-request-id", b"")
        resp_headers = [
            (b"content-type", b"application/json; charset=utf-8"),
            (b"content-length", str(len(body)).encode("latin-1")),
            (b"retry-after", str(int(retry_after + 0.999)).encode("latin-1")),
        ]
        if rid:
            resp_headers.append((b"x-request-id", rid))
        await send({"type": "http.response.start", "status": 429, "headers": resp_headers})
        await send({"type": "http.response.body", "body": body})
