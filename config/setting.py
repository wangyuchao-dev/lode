"""全局配置：改这里就能改行为，不用翻业务代码。

原则：只放两类参数 ——
  1. 跨多个文件重复出现的（模型名等）
  2. 需要按场景调的（chunk_size、min_score 等）
只在某个函数里用一次的局部常量留在原处，避免「配置地狱」。

环境分层：`APP_ENV` 取 development / test / production，
影响默认值与日志格式；敏感值（Key、密码）一律只从环境变量读，不写进代码。
"""

import os
from dataclasses import dataclass
from pathlib import Path

# 项目根目录（AI_project）；不管从哪个目录运行都算得对
_PROJECT_ROOT = Path(__file__).resolve().parent.parent

VALID_ENVS = ("development", "test", "production")


@dataclass
class QaConfig:
    """
    全局配置：改这里就能改行为，不用翻业务代码。

    原则 —— 只放两类参数：
      1. 跨多个文件重复出现的（比如模型名，原来散在 5 个文件里）
      2. 需要按场景调的（比如 chunk_size、min_score）
    只在某个函数里用一次的局部常量（比如流式读的 4096、并发的 max_workers）
    留在原处，不进这里，否则会变成「配置地狱」。
    """

    # ===== 环境 =====
    env: str = "development"  # development / test / production

    # ===== 模型 =====
    chat_model: str = "deepseek-v4-flash-0731"  # 意图识别 / 改写 / 生成 / 摘要
    rerank_model: str = "qwen3-rerank"  # 精排
    embedding_model: str = "text-embedding-v1"  # 向量化

    # ===== 文本切分 =====
    chunk_size: int = 200
    chunk_overlap: int = 20

    # ===== 检索 =====
    recall_k: int = 8  # 每路召回的条数（向量 / BM25 各取这么多）
    rrf_k: int = 60  # RRF 融合常数，论文默认 60
    # 向量权重略高于 BM25：BM25 会因高频词（如「请假」「工资」）把错误片段顶上来，
    # 实测 0.7/0.3 比等权好 —— 员工手册从 7/9 恢复到 8/9，技术手册保持 8/8
    dense_weight: float = 0.7
    bm25_weight: float = 0.3
    # 检索模式：hybrid = 向量 + BM25；vector = 仅向量。
    # 纯向量基线必须显式走这个开关，不能靠把 bm25_weight 设成 0 混过去 ——
    # 旧实现即使权重为 0 也会调用 BM25，并把零分候选留在融合结果里。
    retrieval_mode: str = "hybrid"
    rerank_top_n: int = 3  # 最终条数上限（保护用，不是目标值）
    # 精排候选池。最终能装几条由上下文预算决定，不是由这个数决定 ——
    # 参考 LightRAG 的做法：只设总预算，用预算倒推条数。
    # 两套独立限制（top_k 和 budget）会打架：父子分块后一个父块 926 字，
    # top_k=3 想装 3 个必然超预算，用户看到的「3 条」永远落空。
    rerank_candidate_n: int = 8
    # 相关性下限。低于它的片段直接丢弃。
    # 0.3 实测几乎不过滤任何东西（20 道静态题 0 道为空），所以提到 0.45：
    # 宁可少给几条高置信证据，也不想把 0.32 这种半相关的塞进上下文。
    min_score: float = 0.45
    # 降级阈值：正常检索一条都不剩时才用它，且只取 top-1（宁少勿滥）。
    # 存在的理由：0.45 会砍掉一部分「措辞不同但答案确实在」的题（实测 5/20），
    # 这些题的 top1 落在 0.35~0.46，放宽一次能救回来；低于 0.35 的就不该救。
    min_score_relaxed: float = 0.35
    relaxed_top_n: int = 1  # 降级时最多留几条，不整批放回
    # 降级开关。关掉就是纯严格模式（没就到「未找到」）。
    # 留着开关是因为它的收益和语料强相关：当前 3 份短文档上，
    # 被救回的题本来就没有答案，收益观测不到；换成几万字的长文档才会体现。
    enable_relaxed: bool = True

    # ===== 父子分块 =====
    # 文档超过这个字数才启用「子块检索 + 父块喂模型」。
    # 阈值来自实测：3 页的文档用不用它答案完全一样，只多一层复杂度；
    # 7000 字、有章节结构的文档上，它用 1 条检索就拿到整章上下文，
    # 而普通切分堆到 4 条仍覆盖不全。
    parent_child_min_chars: int = 5000
    parent_child_enabled: bool = True

    # ===== 生产运行 =====
    # 接口鉴权。空字符串表示不校验（只允许在开发环境这样）。
    # 生产必须设置，且长度不少于 16 —— 短密钥等于没有。
    api_key: str = ""
    # 允许的跨源，逗号分隔。生产不能用 *（浏览器会把任何站点都放进来）
    cors_origins: str = "*"
    # 每客户端每分钟请求上限（按 API Key 或 IP 计），0 表示关闭。
    # 主要保护 /api/chat 这类会触发模型调用的接口 —— 一次调用就是真金白银。
    rate_limit_per_minute: int = 60
    # 单个上传文件上限（MB）。FastAPI 默认不限制，一个 2G 的文件能打满内存。
    max_upload_mb: int = 30
    # 优雅停机等待秒数：收到 SIGTERM 后等正在处理的请求结束再退出
    graceful_shutdown_seconds: int = 20

    # ===== 链路追踪 =====
    # 默认关闭：单机演示不需要，线上排查才开。关闭时 span() 走 no-op，几乎零开销。
    # 开着它的价值是能回答「这一次请求，时间花在哪一段」——
    # metrics 只给整体计数，llm_trace 只给模型调用，中间的检索各段没人记。
    enable_tracing: bool = False
    # console = 打到 stderr（本地看链路，不需要 collector）
    # file    = 追加写 runtime/traces.jsonl，/trace 页面直接读（默认，起服务就能看）
    # otlp    = 发到 OTLP HTTP 端点（接 Jaeger / Tempo / Phoenix / Langfuse）
    otel_exporter: str = "file"
    otel_trace_file: str = str(_PROJECT_ROOT / "runtime" / "traces.jsonl")
    otel_endpoint: str = "http://127.0.0.1:4318/v1/traces"
    otel_service_name: str = "lode"
    # 是否把「问题原文 / 答案原文」写进 span（OpenInference 的 input.value / output.value）。
    # 默认关：企业知识库的提问本身可能就是敏感信息，而追踪面板的访问控制通常比业务库松。
    # 排查内容相关问题时临时打开（OTEL_RECORD_CONTENT=1），平时只靠长度和枚举定位。
    otel_record_content: bool = False

    # ===== 记忆 =====
    history_limit: int = 6  # 喂给模型的最近消息条数
    # 上下文总预算（按 token 估）：证据全塞进去会挤掉对话历史，
    # 也会让模型抓不住重点。超预算的整条丢弃，不做截断（半句话比没有更误导）。
    context_budget: int = 2600
    # 记忆落库路径：历史 / 事实槽 / 摘要都存在这个 SQLite 文件里，进程重启不丢。
    # 想换成 Redis，只改 agent/persistence.py，上层三个 Manager 不用动。
    memory_db_path: str = str(_PROJECT_ROOT / "runtime" / "memory.db")

    # ===== 向量库 =====
    # 用绝对路径，避免 "../" 把数据建到项目外面去
    chroma_root_dir: str = str(_PROJECT_ROOT / "indexing" / "chroma_db")
    collection_prefix: str = "pdf_qa"

    # ---------------------------------------------------------------- #

    @classmethod
    def load(cls) -> "QaConfig":
        """按环境变量覆盖默认值。

        为什么不在字段默认值里直接写 os.getenv：
        dataclass 的默认值在**类定义时**求值，测试里改环境变量就不生效了。
        这里改成实例化后再读，测试可以放心地 monkeypatch。
        """
        cfg = cls()
        cfg.env = os.getenv("APP_ENV", cfg.env).strip().lower()
        if cfg.env not in VALID_ENVS:
            raise ValueError(f"APP_ENV 只能是 {VALID_ENVS}，当前是 {cfg.env!r}")

        # 模型可按环境切换（例如测试环境用便宜的模型）
        cfg.chat_model = os.getenv("CHAT_MODEL", cfg.chat_model)
        cfg.embedding_model = os.getenv("EMBEDDING_MODEL", cfg.embedding_model)
        cfg.rerank_model = os.getenv("RERANK_MODEL", cfg.rerank_model)

        # 检索参数偶尔要在线上临时调，留出口但不在 .env 里默认写死
        for name, cast in (("MIN_SCORE", float), ("RECALL_K", int), ("RERANK_TOP_N", int)):
            raw = os.getenv(name)
            if raw:
                setattr(cfg, name.lower(), cast(raw))
        cfg.retrieval_mode = os.getenv("RETRIEVAL_MODE", cfg.retrieval_mode).strip().lower()
        if cfg.retrieval_mode not in ("hybrid", "vector"):
            raise ValueError("RETRIEVAL_MODE 只能是 hybrid 或 vector")

        # 生产运行参数：一律从环境变量读，不写进代码
        cfg.api_key = os.getenv("API_KEY", cfg.api_key).strip()
        cfg.cors_origins = os.getenv("CORS_ORIGINS", cfg.cors_origins).strip()
        for name, cast in (
            ("RATE_LIMIT_PER_MINUTE", int),
            ("MAX_UPLOAD_MB", int),
            ("GRACEFUL_SHUTDOWN_SECONDS", int),
        ):
            raw = os.getenv(name)
            if raw:
                setattr(cfg, name.lower(), cast(raw))

        # 追踪开关：环境变量里写成 "1"/"true"/"yes" 都算开
        raw = os.getenv("ENABLE_TRACING")
        if raw is not None:
            cfg.enable_tracing = raw.strip().lower() in ("1", "true", "yes", "on")
        cfg.otel_exporter = os.getenv("OTEL_EXPORTER", cfg.otel_exporter).strip().lower()
        cfg.otel_endpoint = os.getenv("OTEL_ENDPOINT", cfg.otel_endpoint).strip()
        cfg.otel_service_name = os.getenv("OTEL_SERVICE_NAME", cfg.otel_service_name).strip()
        cfg.otel_trace_file = os.getenv("OTEL_TRACE_FILE", cfg.otel_trace_file).strip()
        raw = os.getenv("OTEL_RECORD_CONTENT")
        if raw is not None:
            cfg.otel_record_content = raw.strip().lower() in ("1", "true", "yes", "on")

        return cfg

    @property
    def cors_origin_list(self) -> list[str]:
        """把逗号分隔的字符串拆成列表；* 单独处理。"""
        raw = (self.cors_origins or "").strip()
        if not raw or raw == "*":
            return ["*"]
        return [x.strip() for x in raw.split(",") if x.strip()]

    @property
    def is_production(self) -> bool:
        return self.env == "production"
