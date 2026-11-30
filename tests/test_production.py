"""生产能力的回归测试：配置校验、鉴权、限流、指标、上传安全。

这一组和 test_wiring 的分工：
    test_wiring 测「业务链路接对了没有」；
    这里测「暴露在公网上会不会出事」。
"""

import os
import unittest
from unittest.mock import patch

from config.setting import QaConfig
from core.config_check import check_config
from core.metrics import Metrics, normalize_path


def _cfg(**env) -> QaConfig:
    """按给定环境变量构造配置。必须 clear 掉可能残留的同名变量。"""
    base = {"DASHSCOPE_API_KEY": "test-key"}
    base.update(env)
    with patch.dict(os.environ, base, clear=False):
        for k, v in env.items():
            os.environ[k] = v
        return QaConfig.load()


class TestConfigCheck(unittest.TestCase):
    """配置不对时，生产必须起不来"""

    def test_production_without_api_key_refuses_to_start(self):
        cfg = _cfg(APP_ENV="production")
        cfg.api_key = ""
        errors, _ = check_config(cfg)
        self.assertTrue(any("API_KEY" in e for e in errors), errors)

    def test_short_api_key_rejected(self):
        cfg = _cfg(APP_ENV="production")
        cfg.api_key = "123456"
        errors, _ = check_config(cfg)
        self.assertTrue(any("太短" in e for e in errors), errors)

    def test_production_wildcard_cors_rejected(self):
        cfg = _cfg(APP_ENV="production")
        cfg.api_key = "a" * 32
        cfg.cors_origins = "*"
        errors, _ = check_config(cfg)
        self.assertTrue(any("CORS" in e for e in errors), errors)

    def test_production_full_config_passes(self):
        cfg = _cfg(APP_ENV="production")
        cfg.api_key = "a" * 32
        cfg.cors_origins = "https://kb.example.com,https://admin.example.com"
        with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "test-key"}, clear=False):
            errors, _ = check_config(cfg)
        self.assertEqual(errors, [])
        self.assertEqual(
            cfg.cors_origin_list, ["https://kb.example.com", "https://admin.example.com"]
        )

    def test_development_missing_key_is_warning_not_error(self):
        """开发环境没 Key 只提醒 —— 留个空壳服务便于先验证端口和健康检查"""
        cfg = _cfg(APP_ENV="development")
        cfg.api_key = ""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DASHSCOPE_API_KEY", None)
            errors, warnings = check_config(cfg)
        self.assertFalse(any("DASHSCOPE" in e for e in errors))
        self.assertTrue(any("DASHSCOPE" in w for w in warnings))


class TestApiKeyMiddleware(unittest.TestCase):
    """鉴权：该拒的拒，该放的放"""

    def _run(self, middleware, path="/api/chat", method="POST", headers=None):
        import asyncio

        sent = []

        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        async def send(message):
            sent.append(message)

        async def receive():
            return {"type": "http.request"}

        scope = {
            "type": "http",
            "method": method,
            "path": path,
            "headers": [(k.encode(), v.encode()) for k, v in (headers or {}).items()],
            "client": ("1.2.3.4", 1234),
        }
        mw = middleware(app)
        asyncio.run(mw(scope, receive, send))
        return sent

    def test_no_key_configured_allows_everything(self):
        """开发环境不配 Key：放行（生产会被启动校验拦住）"""
        from api.security import ApiKeyMiddleware

        sent = self._run(lambda app: ApiKeyMiddleware(app, api_key=""), headers={})
        self.assertEqual(sent[0]["status"], 200)

    def test_missing_credential_is_401(self):
        from api.security import ApiKeyMiddleware

        mw = lambda app: ApiKeyMiddleware(app, api_key="s" * 32)  # noqa: E731
        sent = self._run(mw)
        self.assertEqual(sent[0]["status"], 401)
        self.assertIn(b"www-authenticate", dict(sent[0]["headers"]))

    def test_wrong_key_is_401(self):
        from api.security import ApiKeyMiddleware

        mw = lambda app: ApiKeyMiddleware(app, api_key="s" * 32)  # noqa: E731
        sent = self._run(mw, headers={"authorization": "Bearer wrong-key"})
        self.assertEqual(sent[0]["status"], 401)

    def test_correct_bearer_passes(self):
        from api.security import ApiKeyMiddleware

        key = "s" * 32
        mw = lambda app: ApiKeyMiddleware(app, api_key=key)  # noqa: E731
        sent = self._run(mw, headers={"authorization": f"Bearer {key}"})
        self.assertEqual(sent[0]["status"], 200)

    def test_x_api_key_also_works(self):
        from api.security import ApiKeyMiddleware

        key = "s" * 32
        mw = lambda app: ApiKeyMiddleware(app, api_key=key)  # noqa: E731
        sent = self._run(mw, headers={"x-api-key": key})
        self.assertEqual(sent[0]["status"], 200)

    def test_health_is_public(self):
        """探活不能被鉴权拦住，否则编排会一直判定容器不健康"""
        from api.security import ApiKeyMiddleware

        mw = lambda app: ApiKeyMiddleware(app, api_key="s" * 32)  # noqa: E731
        for path in ("/api/health", "/api/ready", "/api/version", "/metrics"):
            sent = self._run(mw, path=path, method="GET")
            self.assertEqual(sent[0]["status"], 200, path)

    def test_cors_preflight_is_public(self):
        """浏览器预检不带凭证，必须放行"""
        from api.security import ApiKeyMiddleware

        mw = lambda app: ApiKeyMiddleware(app, api_key="s" * 32)  # noqa: E731
        sent = self._run(mw, method="OPTIONS")
        self.assertEqual(sent[0]["status"], 200)


class TestRateLimit(unittest.TestCase):
    """令牌桶：允许突发、约束长期速率"""

    def test_disabled_when_zero(self):
        from api.ratelimit import TokenBucketLimiter

        limiter = TokenBucketLimiter(0)
        self.assertFalse(limiter.enabled)
        for _ in range(1000):
            self.assertTrue(limiter.allow("k")[0])

    def test_burst_then_reject(self):
        from api.ratelimit import TokenBucketLimiter

        limiter = TokenBucketLimiter(60)  # 容量 60
        allowed = sum(1 for _ in range(65) if limiter.allow("k")[0])
        self.assertEqual(allowed, 60, "应允许一次用完桶内 60 个令牌")
        ok, retry = limiter.allow("k")
        self.assertFalse(ok)
        self.assertGreater(retry, 0)

    def test_different_clients_isolated(self):
        from api.ratelimit import TokenBucketLimiter

        limiter = TokenBucketLimiter(2)
        self.assertTrue(limiter.allow("a")[0])
        self.assertTrue(limiter.allow("a")[0])
        self.assertFalse(limiter.allow("a")[0])
        # 另一个客户端不受影响
        self.assertTrue(limiter.allow("b")[0])

    def test_tokens_refill_over_time(self):
        """补充速率按 每分钟上限/60 计算"""
        from api.ratelimit import TokenBucketLimiter

        limiter = TokenBucketLimiter(60)  # 1 个/秒
        for _ in range(60):
            limiter.allow("k")
        self.assertFalse(limiter.allow("k")[0])
        # 手动把 last_seen 往前推 2 秒，模拟时间流逝（不 sleep，测试要快）
        bucket = limiter._buckets["k"]
        bucket.last_seen -= 2.0
        self.assertTrue(limiter.allow("k")[0], "2 秒应补回 2 个令牌")

    def test_chat_costs_more(self):
        """聊天接口按 3 个令牌计 —— 它触发模型调用，比查列表贵"""
        from api.ratelimit import TokenBucketLimiter

        limiter = TokenBucketLimiter(6)
        ok, _ = limiter.allow("k", cost=3.0)
        self.assertTrue(ok)
        ok, _ = limiter.allow("k", cost=3.0)
        self.assertTrue(ok)
        ok, _ = limiter.allow("k", cost=1.0)
        self.assertFalse(ok, "6 个令牌被两次聊天用完后，普通请求也该拒")


class TestMetrics(unittest.TestCase):
    """指标：路径归一化 + Prometheus 文本格式"""

    def test_path_normalization(self):
        self.assertEqual(normalize_path("/api/documents/abc123def456"), "/api/documents/{id}")
        self.assertEqual(normalize_path("/api/chat"), "/api/chat")
        self.assertEqual(normalize_path(""), "/")
        # 页码这种短数字不该被当成 id（4 位以上才算）
        self.assertEqual(normalize_path("/api/docs/12"), "/api/docs/12")

    def test_render_contains_expected_series(self):
        m = Metrics()
        m.observe_request("POST", "/api/chat", 200, 1.5)
        m.observe_request("POST", "/api/chat", 500, 0.2)
        m.incr("cache_hit", 3)
        text = m.render()

        self.assertIn('zy_http_requests_total{method="POST",path="/api/chat",status="200"} 1', text)
        self.assertIn('zy_http_requests_total{method="POST",path="/api/chat",status="500"} 1', text)
        self.assertIn('zy_events_total{kind="cache_hit"} 3', text)
        self.assertIn("zy_http_request_duration_seconds_bucket", text)
        self.assertIn('le="+Inf"', text)
        self.assertIn("zy_uptime_seconds", text)

    def test_histogram_is_cumulative(self):
        """bucket 计数必须是「≤ 上界」的累计值，否则 Prometheus 算出的分位数是错的"""
        m = Metrics()
        m.observe_request("GET", "/x", 200, 0.004)  # 落进 0.005 桶
        m.observe_request("GET", "/x", 200, 0.4)  # 落进 0.5 桶
        text = m.render()

        def bucket_value(le: str) -> int:
            for line in text.splitlines():
                if (
                    line.startswith("zy_http_request_duration_seconds_bucket")
                    and f'le="{le}"' in line
                ):
                    return int(line.rsplit(" ", 1)[1])
            raise AssertionError(le)

        self.assertEqual(bucket_value("0.005"), 1)
        self.assertEqual(bucket_value("0.5"), 2, "0.4 那次也应计入 ≤0.5")
        self.assertEqual(bucket_value("+Inf"), 2)


class TestUploadSafety(unittest.TestCase):
    """上传：文件名清洗 + 大小限制"""

    def test_path_traversal_stripped(self):
        from api.routes.documents import _safe_filename

        self.assertEqual(_safe_filename("../../etc/passwd"), "passwd.pdf")
        self.assertEqual(_safe_filename(r"C:\Windows\system32\conf.pdf"), "conf.pdf")

    def test_odd_characters_removed(self):
        from api.routes.documents import _safe_filename

        name = _safe_filename('a<b>c:d"e|f?.pdf')
        self.assertNotIn("<", name)
        self.assertNotIn(":", name)
        self.assertTrue(name.endswith(".pdf"))

    def test_chinese_name_kept(self):
        from api.routes.documents import _safe_filename

        self.assertEqual(_safe_filename("员工手册（2026）.pdf"), "员工手册（2026）.pdf")

    def test_uppercase_extension_not_doubled(self):
        from api.routes.documents import _safe_filename

        self.assertEqual(_safe_filename("Report.PDF"), "Report.PDF")

    def test_long_name_truncated(self):
        from api.routes.documents import _safe_filename

        name = _safe_filename("很长的名字" * 50 + ".pdf")
        self.assertLessEqual(len(name), 120)

    def test_size_limit_enforced_while_copying(self):
        """边写边计数：Content-Length 撒谎也挡得住"""
        import tempfile

        from fastapi import HTTPException

        from api.routes import documents as doc_mod

        class FakeUpload:
            filename = "big.pdf"

            def __init__(self, total_mb):
                self._left = total_mb * 1024 * 1024
                self.file = self  # 代码里读的是 file.file.read(...)，与 UploadFile 结构一致

            def read(self, n):
                if self._left <= 0:
                    return b""
                take = min(n, self._left, 1024 * 1024)
                self._left -= take
                # 第一块就超过 1MB，用来验证分块计数确实生效
                return b"x" * take

        with tempfile.TemporaryDirectory() as tmp:
            original = doc_mod.UPLOAD_DIR
            doc_mod.UPLOAD_DIR = tmp
            try:
                with self.assertRaises(HTTPException) as ctx:
                    doc_mod._save_upload(FakeUpload(total_mb=5), max_mb=2)
                self.assertEqual(ctx.exception.status_code, 413)
                # 超限后不能留下半截文件
                self.assertEqual(os.listdir(tmp), [])
            finally:
                doc_mod.UPLOAD_DIR = original


if __name__ == "__main__":
    unittest.main()
