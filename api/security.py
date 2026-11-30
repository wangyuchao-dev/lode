"""接口鉴权：一个 API Key，走 Bearer 或 X-API-Key 头。

为什么不上 JWT / OAuth：
    这是内部工具，没有多租户、没有第三方登录需求。一个预共享密钥就能挡住
    「公网裸奔被扫到」这个最现实的风险。等真有多用户和权限分级，再换 JWT 不迟 ——
    那时鉴权点仍然只有这一处，替换成本低。

为什么用 compare_digest：
    普通字符串比较会在第一个不同字符处返回，攻击者能靠响应时间逐位猜出密钥。
    compare_digest 的耗时与内容无关。

公开路径（不需要 Key）：
    /api/health  存活检查 —— 容器编排要探活，不能要求它带凭证
    /api/ready   就绪检查
    /api/version 版本信息
    /metrics     指标抓取 —— 由内网 Prometheus 拉，靠网络隔离而不是密钥
    /docs /openapi.json 接口文档（生产可关，见 main.py）
    静态前端（挂载在 /）
"""

import hmac
import logging
import os

log = logging.getLogger("api.security")

# 这些路径不校验 Key：编排探活、指标抓取、接口文档
PUBLIC_PATHS = {
    "/api/health",
    "/api/ready",
    "/api/version",
    "/metrics",
    "/docs",
    "/openapi.json",
    "/redoc",
}


def _client_key(headers: dict) -> str:
    """从请求头里取出调用方给的 Key，支持两种写法。"""
    auth = (headers.get(b"authorization") or b"").decode("latin-1").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (headers.get(b"x-api-key") or b"").decode("latin-1").strip()


class ApiKeyMiddleware:
    """纯 ASGI 中间件，不碰 body —— 否则 SSE 流式会被攒住。"""

    def __init__(self, app, api_key: str) -> None:
        self.app = app
        self.api_key = api_key
        # 预编码，避免每个请求都做一次
        self._expected = api_key.encode("utf-8")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        # 未配置 Key：放行（开发环境）。生产环境启动时已由 config_check 拦下。
        if not self.api_key:
            return await self.app(scope, receive, send)

        path = scope.get("path", "")

        # CORS 预检不带凭证，必须放行，否则浏览器所有跨源请求都会失败
        if scope.get("method") == "OPTIONS":
            return await self.app(scope, receive, send)

        # 公开路径 + 静态资源（/ 下挂的是前端单页）
        if path in PUBLIC_PATHS or not path.startswith("/api/"):
            return await self.app(scope, receive, send)

        headers = dict(scope.get("headers") or [])
        provided = _client_key(headers)

        if not provided or not hmac.compare_digest(provided.encode("utf-8"), self._expected):
            client = (scope.get("client") or ("?", 0))[0]
            # 只记录「谁在试」，不记录试的 Key —— 日志里不该出现凭证
            log.warning("鉴权失败 path=%s client=%s 有Key=%s", path, client, bool(provided))
            await self._reject(send, headers)
            return

        await self.app(scope, receive, send)

    @staticmethod
    async def _reject(send, headers: dict) -> None:
        import json

        body = json.dumps(
            {
                "detail": "未授权：请在 Authorization: Bearer <API_KEY> 或 X-API-Key 头中提供有效密钥"
            },
            ensure_ascii=False,
        ).encode("utf-8")
        rid = headers.get(b"x-request-id", b"")
        resp_headers = [
            (b"content-type", b"application/json; charset=utf-8"),
            (b"content-length", str(len(body)).encode("latin-1")),
            (b"www-authenticate", b'Bearer realm="zhiyuan"'),
        ]
        if rid:
            resp_headers.append((b"x-request-id", rid))
        await send({"type": "http.response.start", "status": 401, "headers": resp_headers})
        await send({"type": "http.response.body", "body": body})


def generate_key_hint() -> str:
    """给运维用的密钥生成命令（文档里引用，避免有人手打弱密钥）。"""
    return 'python -c "import secrets; print(secrets.token_urlsafe(32))"'


def current_key() -> str:
    """当前生效的 Key，供测试与启动日志使用。"""
    return (os.getenv("API_KEY") or "").strip()
