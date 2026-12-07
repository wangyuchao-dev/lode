"""
FastAPI 应用装配层（只做四件事：校验配置、建 app、加中间件、挂路由）。

设计约束：
    · 这个文件不写任何业务逻辑 —— 业务在 agent/ 与 querying/ 里，
      接口层只负责「收请求 → 调 agent → 转成响应结构」。
    · 依赖（Agent / IndexingPipeline）全部通过 api/deps.py 拿，且是懒加载，
      所以没配 DASHSCOPE_API_KEY 时进程也能起来，至少 /api/health 能自检。
      —— 但生产环境相反：配置不全直接拒绝启动，见 core/config_check.py。
    · 装配做成 create_app(config) 工厂，模块级 `app` 只是它的默认产物。
      原因：鉴权、限流、CORS 的行为全都取决于配置，模块级单例只测得到一种配置；
      有了工厂，测试才能构造「开了鉴权 / 换了限流阈值」的实例来验行为。
      这也是 FastAPI 官方推荐的 app factory 形态。

中间件顺序（请求从外到内）：
    CORS → 指标 → 请求 ID/访问日志 → 鉴权 → 限流 → 路由

    为什么鉴权在限流之前：未授权的请求不该消耗限流额度，
    否则扫描器能替正常用户把桶打空。
    为什么请求 ID 在外层：后面任何一层拒绝（401/429）都要能带上 X-Request-ID，
    否则线上排查时用户报的 id 在日志里找不到。

启动：
    python api/main.py                       # 默认 127.0.0.1:8000
    APP_ENV=production API_KEY=xxx uvicorn api.main:app --host 0.0.0.0 --workers 2

    多 worker 注意：进程内的文档绑定（_session_docs）不共享，
    记忆已落 SQLite 所以不丢；多 worker 下建议把文档绑定也挪到库里，或用 sticky session。
"""

import logging
import os
import sys
from contextlib import asynccontextmanager

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware

from api.middleware import RequestContextMiddleware
from api.ratelimit import RateLimitMiddleware, TokenBucketLimiter
from api.routes import chat, debug, documents, ops, tasks
from api.security import ApiKeyMiddleware
from config.setting import QaConfig
from config.version import __version__
from core.config_check import assert_startable
from core.logging import setup_logging
from core.metrics import MetricsMiddleware, metrics
from core.tracing import init_tracing

log = logging.getLogger("api.main")

_WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")

# 这些路径不该产生追踪 —— 它们的共同点是「用来看系统，而不是用系统」：
#   · 探活/就绪/版本：每分钟被探几次，产生的 span 没有任何排查价值；
#   · /metrics：Prometheus 每 15 秒抓一次；
#   · /api/traces：调用链页面自己 5 秒轮询一次 —— 记录它等于自激，
#     页面越开着数据越多，数据越多页面越忙。
_SKIP_TRACE_PATHS = {"/api/health", "/api/ready", "/api/version", "/api/metrics", "/api/traces"}


def _skip_telemetry(scope) -> bool:
    """FastAPI 原生遥测的 exclude 回调：返回 True 就不给它建 span。"""
    if scope.get("type") != "http":
        return False
    path = scope.get("path", "") or ""
    if path in _SKIP_TRACE_PATHS:
        return True
    # 静态页（/、/trace.html、favicon）不需要追踪
    return not path.startswith("/api/")


def create_app(config: QaConfig | None = None) -> FastAPI:
    """按给定配置装配一个应用实例；不传就用 QaConfig.load()。"""
    cfg = config or QaConfig.load()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # 启动自检放在这里而不是模块导入时：
        #   · uvicorn 启动会触发 lifespan，生产环境照样 fail fast；
        #   · 而 CI 与单测只 import 模块、不启服务，不会被它打断。
        assert_startable(cfg)
        # 追踪按配置初始化；关着的时候 span() 是 no-op，不用在外面判断。
        init_tracing(cfg)
        log.info(
            "服务启动 version=%s env=%s 鉴权=%s 限流=%d/min 上传上限=%dMB",
            __version__,
            cfg.env,
            "开" if cfg.api_key else "关",
            cfg.rate_limit_per_minute,
            cfg.max_upload_mb,
        )
        yield
        # 收到 SIGTERM 后 uvicorn 先停止接新连接，再等这里的清理。
        # 真正「等进行中请求结束」靠 uvicorn 的 timeout_graceful_shutdown（见 __main__）。
        log.info(
            "收到退出信号，停止接收新请求，等待进行中的请求结束（最多 %ds）",
            cfg.graceful_shutdown_seconds,
        )

    application = FastAPI(
        title="矿脉 · 企业知识智能中枢",
        description="RAG 知识库问答 Agent：意图识别 + 三层记忆（历史/事实/摘要）+ "
        "混合检索（稠密向量 + BM25 + RRF）+ 精排 + 阈值过滤，支持多文档与流式输出",
        version=__version__,
        lifespan=lifespan,
        # FastAPI 0.165 起内置 OpenTelemetry：只要全局 TracerProvider 被配置过
        # （我们的 init_tracing 会配），框架就会自动给每个请求建 span。
        # 这解释了「自己没写 span 也一直有新数据」—— 那是框架打的，不是业务打的。
        telemetry={
            # 保留请求级 span（能看一次 /api/chat 的总耗时），
            # 关掉 dependencies / endpoint / serialization 三个细粒度 span：
            # 它们和聊天页自己的 chat span 重复，只会把瀑布图撑长。
            "operation_spans": False,
            "exclude": _skip_telemetry,
        },
    )

    # ---------- 中间件（后加的在外层） ----------
    limiter = TokenBucketLimiter(cfg.rate_limit_per_minute)
    application.add_middleware(RateLimitMiddleware, limiter=limiter)  # 最内：限流
    application.add_middleware(ApiKeyMiddleware, api_key=cfg.api_key)  # 次内：鉴权
    application.add_middleware(RequestContextMiddleware)  # 请求 ID + 访问日志
    application.add_middleware(MetricsMiddleware)  # 指标统计

    # CORS 最外层：跨源预检要在鉴权之前被应答，否则浏览器拿不到任何响应头
    application.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origin_list,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID"],
    )

    # ---------- 路由 ----------
    @application.get("/metrics", include_in_schema=False)
    def prometheus_metrics() -> Response:
        """Prometheus 抓取端点。靠网络隔离保护，不走 API Key（内网 Prometheus 拉）。"""
        return Response(content=metrics.render(), media_type="text/plain; version=0.0.4")

    # 三组职责边界：运维 / 文档离线建库 / 在线问答
    application.include_router(ops.router)  # GET /api/health、/api/ready、/api/version
    application.include_router(documents.router)  # POST/GET/DELETE /api/documents
    application.include_router(chat.router)  # POST /api/chat、/api/chat/stream、POST /api/reset
    application.include_router(tasks.router)  # GET /api/tasks/{id}、/api/tasks
    application.include_router(debug.router)  # POST /api/search、GET /api/documents/{hash}/chunks

    # 前端单页：挂在根路径，打开 http://127.0.0.1:8000 就是聊天界面。
    # 必须放在 include_router 之后 —— mount("/") 会兜住所有未匹配路径，
    # api 路由先注册就先匹配，不会被它抢走。
    if os.path.isdir(_WEB_DIR):
        from fastapi.staticfiles import StaticFiles

        application.mount("/", StaticFiles(directory=_WEB_DIR, html=True), name="web")

    return application


_config = QaConfig.load()
setup_logging(env=_config.env, level=os.getenv("LOG_LEVEL", "INFO"))
app = create_app(_config)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host="127.0.0.1",
        port=8000,
        # 优雅停机：收到 SIGTERM 后给进行中的请求这么多秒收尾，超时才强杀。
        # SSE 长连接会被这个值兜住。
        timeout_graceful_shutdown=_config.graceful_shutdown_seconds,
    )
