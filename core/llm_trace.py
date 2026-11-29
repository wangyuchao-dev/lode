"""LLM 调用记账：每次调模型的耗时、输入输出规模、成功与否。

为什么需要：
    现在只知道「一轮问答 1.7 秒」，不知道这 1.7 秒被谁吃掉了。
    拆开看才能回答运维最常问的三个问题：
      · 到底是意图、改写还是生成慢？
      · 模型开始报错了吗？（失败率是不是在涨）
      · 上下文是不是越喂越长？（prompt 字符数在涨 = 预算失效）

为什么记字符不记 token：
    token 数取决于模型的分词器，各家不一样，本地估的数和账单上的数对不上，
    写出来反而误导。字符数是确定量，配合「同一模型下相对变化」足够定位问题。
    真要精确 token，接模型的 usage 字段，那是另一件事。

写入失败不能影响主流程：
    记账是旁路。库锁了、盘满了，也不能让用户的问题答不出来 ——
    所以整个 record 用 try 包住，异常只记日志。
"""

import logging
import time
from contextlib import contextmanager

from core.store import get_store

log = logging.getLogger("core.llm_trace")


def record(
    *,
    step: str,
    model: str,
    started_at: float,
    prompt_chars: int = 0,
    output_chars: int = 0,
    ok: bool = True,
    error: str = "",
    session_id: str | None = None,
) -> None:
    """记录一次调用。started_at 是 time.perf_counter() 的起点。"""
    latency_ms = (time.perf_counter() - started_at) * 1000
    try:
        get_store().record_llm_call(
            step=step,
            model=model,
            latency_ms=latency_ms,
            session_id=session_id,
            prompt_chars=prompt_chars,
            output_chars=output_chars,
            ok=ok,
            error=error,
        )
    except Exception as exc:  # 记账失败不能拖垮问答
        log.warning("LLM 调用记录写入失败：%s: %s", type(exc).__name__, exc)


@contextmanager
def timed(step: str, model: str, prompt_chars: int = 0, session_id: str | None = None):
    """用 with 包住一次调用，自动记录耗时与异常。

        with timed("answer", model, len(question) + len(context)):
            out = llm.invoke(payload)

    out_chars 由调用方在块内通过 tracker.output_chars 赋值，
    因为要拿到返回值之后才知道长度。
    """
    state = {"output_chars": 0, "error": ""}
    started = time.perf_counter()
    try:
        yield state
        record(
            step=step,
            model=model,
            started_at=started,
            prompt_chars=prompt_chars,
            output_chars=state["output_chars"],
            ok=True,
            session_id=session_id,
        )
    except Exception as exc:
        record(
            step=step,
            model=model,
            started_at=started,
            prompt_chars=prompt_chars,
            output_chars=state["output_chars"],
            ok=False,
            error=f"{type(exc).__name__}: {exc}",
            session_id=session_id,
        )
        raise
