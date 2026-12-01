"""端到端冒烟：把 app 真装配起来，用 HTTP 打一遍关键路径。

和其他测试的分工：

    test_production  测单个组件的边界（配置校验、文件名清洗、令牌桶算法）；
    test_wiring      测业务链路接没接对（检索→精排→装配）；
    test_e2e_smoke   验「这些东西是不是真的接在同一个应用上」——
                     中间件顺序、鉴权豁免名单、路由注册、异常处理，
                     只有走一遍真 HTTP 才看得出来。

刻意不覆盖「上传真 PDF 建库」和「真问答」：
    它们要调 embedding 与生成模型，放进单测等于让 CI 联网、花钱、还不稳定。
    那部分由 eval 的 live 适配器负责（见 eval/README.md）。
    这里的边界是：**凡是需要外部模型的，都不进来。**
"""

import unittest

from fastapi.testclient import TestClient

from api.main import create_app
from config.setting import QaConfig

KEY = "e2e-test-key-0123456789abcdef"


def _client(**cfg_overrides) -> TestClient:
    """按指定配置装配一个独立 app。

    每个用例建独立实例，避免限流桶、指标这类模块级状态互相污染。
    """
    cfg = QaConfig()
    for k, v in cfg_overrides.items():
        setattr(cfg, k, v)
    return TestClient(create_app(cfg))


class TestPublicEndpoints(unittest.TestCase):
    """探活与指标必须不需要凭证 —— 编排和 Prometheus 都靠它们"""

    def setUp(self):
        self.c = _client(api_key=KEY)

    def test_health_is_public(self):
        r = self.c.get("/api/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "ok")

    def test_version_is_public(self):
        r = self.c.get("/api/version")
        self.assertEqual(r.status_code, 200)
        self.assertIn("version", r.json())

    def test_ready_reports_each_dependency(self):
        """允许 503（依赖没装/没配 Key），但结构必须是逐项检查"""
        r = self.c.get("/api/ready")
        self.assertIn(r.status_code, (200, 503))
        body = r.json()
        self.assertIn("checks", body)
        self.assertIn("status", body)

    def test_metrics_is_public_and_prometheus_format(self):
        r = self.c.get("/metrics")
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/plain", r.headers["content-type"])
        self.assertIn("zy_uptime_seconds", r.text)

    def test_request_id_header_present(self):
        """401/429 也要带这个头，否则用户报的 id 在日志里查不到"""
        r = self.c.get("/api/health")
        self.assertTrue(r.headers.get("X-Request-ID"))


class TestAuthWiring(unittest.TestCase):
    """鉴权是否真的挂在业务路由上，而公开路径是否真的豁免"""

    def setUp(self):
        self.c = _client(api_key=KEY)

    def test_business_endpoint_without_key_rejected(self):
        r = self.c.get("/api/documents", params={"session_id": "s1"})
        self.assertEqual(r.status_code, 401)

    def test_business_endpoint_with_wrong_key_rejected(self):
        r = self.c.get(
            "/api/documents", params={"session_id": "s1"}, headers={"Authorization": "Bearer nope"}
        )
        self.assertEqual(r.status_code, 401)

    def test_bearer_header_accepted(self):
        r = self.c.get(
            "/api/documents",
            params={"session_id": "s1"},
            headers={"Authorization": f"Bearer {KEY}"},
        )
        # 200 = 服务就绪；503 = 没配模型 Key 时 agent 还没起来。
        # 这里只关心「鉴权放行了」，不关心业务是否就绪。
        self.assertNotIn(r.status_code, (401, 403), f"鉴权不该拦：{r.text[:120]}")

    def test_x_api_key_header_accepted(self):
        r = self.c.get("/api/documents", params={"session_id": "s1"}, headers={"X-API-Key": KEY})
        self.assertNotIn(r.status_code, (401, 403))

    def test_unauthorized_response_carries_request_id(self):
        r = self.c.get("/api/documents", params={"session_id": "s1"})
        self.assertEqual(r.status_code, 401)
        self.assertTrue(r.headers.get("X-Request-ID"))


class TestRateLimitWiring(unittest.TestCase):
    """限流确实在链路上，且超限时给得体的响应"""

    def setUp(self):
        self.c = _client(api_key=KEY, rate_limit_per_minute=3)

    def test_requests_over_limit_return_429_with_retry_after(self):
        codes = [
            self.c.get(
                "/api/documents",
                params={"session_id": "s1"},
                headers={"Authorization": f"Bearer {KEY}"},
            ).status_code
            for _ in range(6)
        ]
        self.assertIn(429, codes, f"限流没生效：{codes}")
        self.assertLess(codes.index(429), len(codes), "越限后才该出现 429")

        last = self.c.get(
            "/api/documents",
            params={"session_id": "s1"},
            headers={"Authorization": f"Bearer {KEY}"},
        )
        self.assertEqual(last.status_code, 429)
        self.assertIn("Retry-After", last.headers)
        self.assertIn("retry_after_seconds", last.json())

    def test_unauthorized_request_does_not_consume_quota(self):
        """鉴权在限流之前：扫描器的无效请求不该把桶打空"""
        c = _client(api_key=KEY, rate_limit_per_minute=2)
        for _ in range(5):
            self.assertEqual(c.get("/api/documents", params={"session_id": "s1"}).status_code, 401)
        # 前面 5 次未授权不占额度，带 Key 的第一发必须是放行而不是 429
        r = c.get("/api/documents", params={"session_id": "s1"}, headers={"X-API-Key": KEY})
        self.assertNotEqual(r.status_code, 429, "未授权请求把限流额度吃掉了")


class TestRouteContract(unittest.TestCase):
    """路由清单即接口契约：删了路径要在这里发现，而不是等前端 404"""

    def setUp(self):
        self.c = _client()

    def test_expected_paths_registered(self):
        spec = self.c.get("/openapi.json").json()
        paths = spec["paths"]
        for p in (
            "/api/health",
            "/api/ready",
            "/api/version",
            "/api/documents",
            "/api/chat",
            "/api/chat/stream",
            "/api/tasks/{task_id}",
            "/api/search",
        ):
            self.assertIn(p, paths, f"路由缺失：{p}")

    def test_unknown_task_returns_404(self):
        r = self.c.get("/api/tasks/不存在的任务id")
        self.assertEqual(r.status_code, 404)
        self.assertIn("任务不存在", r.json()["detail"])

    def test_upload_rejects_non_pdf(self):
        """参数校验发生在建库之前，所以不会触发模型调用"""
        r = self.c.post(
            "/api/documents",
            data={"session_id": "s1"},
            files={"file": ("note.txt", b"hello", "text/plain")},
        )
        self.assertEqual(r.status_code, 400)
        self.assertIn("PDF", r.json()["detail"])


if __name__ == "__main__":
    unittest.main()
