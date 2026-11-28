"""启动自检：配置不对就别让进程起来。

为什么必须 fail fast：
    一个鉴权没开、CORS 全放行的服务挂在公网上，通常几小时内就会被扫描器发现，
    然后拿 Chat 接口刷模型额度 —— 单次调用是真金白银。等到半夜被告警叫醒，
    损失已经发生。启动时大声失败，比运行中悄悄降级便宜得多。

分级：
    errors   —— 直接拒绝启动（缺 Key、生产没鉴权、生产 CORS 为 *）
    warnings —— 允许启动，但打印出来（开发环境没鉴权、生产没配 Redis）
"""

import os

from config.setting import QaConfig


def check_config(cfg: QaConfig) -> tuple[list[str], list[str]]:
    """返回 (errors, warnings)。errors 非空时调用方应当终止启动。"""
    errors: list[str] = []
    warnings: list[str] = []

    # ---------- 模型 Key ----------
    # 生产环境缺 Key 直接拒绝启动；开发环境只提醒 ——
    # 留一个能起来的空壳服务，便于先确认端口、健康检查、镜像是否正常，
    # 再去配 Key。全拒绝的话，排障时会分不清是配置错还是服务本身起不来。
    if not os.getenv("DASHSCOPE_API_KEY"):
        msg = "缺少环境变量 DASHSCOPE_API_KEY —— 没有它向量化与生成都调不了，问答和建库都会失败。"
        (errors if cfg.is_production else warnings).append(msg)

    if cfg.max_upload_mb <= 0:
        errors.append(f"MAX_UPLOAD_MB 必须大于 0，当前是 {cfg.max_upload_mb}")

    if cfg.rate_limit_per_minute < 0:
        errors.append(f"RATE_LIMIT_PER_MINUTE 不能为负，当前是 {cfg.rate_limit_per_minute}")

    # ---------- 生产环境额外要求 ----------
    if cfg.is_production:
        if not cfg.api_key:
            errors.append(
                "生产环境必须设置 API_KEY。没有鉴权时任何人都能调用 /api/chat，"
                '直接消耗你的模型额度。生成一个：python -c "import secrets;print(secrets.token_urlsafe(32))"'
            )
        elif len(cfg.api_key) < 16:
            errors.append(
                f"API_KEY 太短（{len(cfg.api_key)} 位）。少于 16 位等于没有，建议至少 32 位随机串。"
            )

        if "*" in cfg.cors_origin_list:
            errors.append(
                "生产环境 CORS_ORIGINS 不能为 *。请填具体域名，例如 "
                "https://kb.example.com（多个用逗号分隔）。"
            )

        if not os.getenv("REDIS_URL"):
            warnings.append(
                "生产环境未配置 REDIS_URL，检索缓存退化为进程内缓存："
                "多副本之间不共享，重启即失效。功能可用，但命中率会低很多。"
            )

        if os.getenv("LOG_LEVEL", "").upper() == "DEBUG":
            warnings.append("生产环境 LOG_LEVEL=DEBUG 会产生大量日志，建议 INFO。")

    # ---------- 非生产环境的提醒 ----------
    else:
        if not cfg.api_key:
            warnings.append(
                f"当前是 {cfg.env} 环境且未设置 API_KEY，接口不鉴权。"
                "仅限本机调试，不要用这个配置对外提供服务。"
            )
        if "*" in cfg.cors_origin_list:
            warnings.append("CORS 允许所有来源（*），仅限开发环境。")

    return errors, warnings


def assert_startable(cfg: QaConfig) -> None:
    """errors 非空就抛异常，中断启动。"""
    errors, warnings = check_config(cfg)
    for w in warnings:
        print(f"[config] 提醒：{w}")
    if errors:
        detail = "\n".join(f"  - {e}" for e in errors)
        raise RuntimeError(f"配置检查未通过，拒绝启动：\n{detail}")
