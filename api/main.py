"""
FastAPI 应用装配层（只做四件事：校验配置、建 app、加中间件、挂路由）。

设计约束：
    · 这个文件不写任何业务逻辑 —— 业务在 agent/ 与 querying/ 里，
      接口层只负责「收请求 → 调 agent → 转成响应结构」。
    · 依赖（Agent / IndexingPipeline）全部通过 api/deps.py 拿，且是懒加载，
      所以没配 DASHSCOPE_API_KEY 时进程也能起来，至少 /api/health 能自检。
      —— 但生产环境相反：配置不全直接拒绝启动，见 core/config_check.py。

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

_config = QaConfig.load()
setup_logging(env=_config.env, level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("api.main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动自检放在这里而不是模块导入时：
    #   · uvicorn 启动会触发 lifespan，生产环境照样 fail fast；
    #   · 而 CI 与单测只 import 模块、不启服务，不会被它打断。
    assert_startable(_config)
    log.info(
        "服务启动 version=%s env=%s 鉴权=%s 限流=%d/min 上传上限=%dMB",
        __version__,
        _config.env,
        "开" if _config.api_key else "关",
        _config.rate_limit_per_minute,
        _config.max_upload_mb,
    )
    yield
    # 收到 SIGTERM 后 uvicorn 先停止接新连接，再等这里的清理。
    # 真正「等进行中请求结束」靠 uvicorn 的 timeout_graceful_shutdown（见 __main__）。
    log.info(
        "收到退出信号，停止接收新请求，等待进行中的请求结束（最多 %ds）",
        _config.graceful_shutdown_seconds,
    )


app = FastAPI(
    title="知渊 · 企业知识智能中枢",
    description="RAG 知识库问答 Agent：意图识别 + 三层记忆（历史/事实/摘要）+ "
    "混合检索（稠密向量 + BM25 + RRF）+ 精排 + 阈值过滤，支持多文档与流式输出",
    version=__version__,
    lifespan=lifespan,
)

# ---------- 中间件（后加的在外层） ----------
_limiter = TokenBucketLimiter(_config.rate_limit_per_minute)
app.add_middleware(RateLimitMiddleware, limiter=_limiter)  # 最内：限流
app.add_middleware(ApiKeyMiddleware, api_key=_config.api_key)  # 次内：鉴权
app.add_middleware(RequestContextMiddleware)  # 请求 ID + 访问日志
app.add_middleware(MetricsMiddleware)  # 指标统计

# CORS 最外层：跨源预检要在鉴权之前被应答，否则浏览器拿不到任何响应头
app.add_middleware(
    CORSMiddleware,
    allow_origins=_config.cors_origin_list,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-ID"],
)


# ---------- 路由 ----------
@app.get("/metrics", include_in_schema=False)
def prometheus_metrics() -> Response:
    """Prometheus 抓取端点。靠网络隔离保护，不走 API Key（内网 Prometheus 拉）。"""
    return Response(content=metrics.render(), media_type="text/plain; version=0.0.4")


# 三组职责边界：运维 / 文档离线建库 / 在线问答
app.include_router(ops.router)  # GET /api/health、/api/ready、/api/version
app.include_router(documents.router)  # POST/GET/DELETE /api/documents
app.include_router(chat.router)  # POST /api/chat、/api/chat/stream、POST /api/reset
app.include_router(tasks.router)  # GET /api/tasks/{id}、/api/tasks
app.include_router(debug.router)  # POST /api/search、GET /api/documents/{hash}/chunks

# 前端单页：挂在根路径，打开 http://127.0.0.1:8000 就是聊天界面。
# 必须放在 include_router 之后 —— mount("/") 会兜住所有未匹配路径，
# api 路由先注册就先匹配，不会被它抢走。
_WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")
if os.path.isdir(_WEB_DIR):
    from fastapi.staticfiles import StaticFiles

    app.mount("/", StaticFiles(directory=_WEB_DIR, html=True), name="web")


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
