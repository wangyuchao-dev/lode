"""检索调试与切分预览：回答「为什么答不出」这类问题。

对标 FastGPT 的「单点搜索测试」和 chunk 管理。
线上最常被问的两件事：
    「这份文档我记得写了，为什么它说没有？」
    「它到底切成了什么，答案是不是被切断了？」
这两个接口就是为回答这两句话准备的，不生成答案、不花生成的钱。
"""

import json
import os

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from api.deps import ServiceNotReady, get_ingestor, get_pipeline

router = APIRouter(prefix="/api", tags=["debug"])


class SearchRequest(BaseModel):
    question: str = Field(..., min_length=1, description="要检索的问题")
    file_hashes: list[str] = Field(..., min_length=1, description="在哪些文档的集合里检索")
    top_k: int = Field(3, ge=1, le=10, description="进入上下文的条数上限")


@router.post("/search", summary="检索调试（不生成答案）")
def search(req: SearchRequest):
    """返回 kept（进了上下文）与 dropped（被阈值挡掉）两批候选。

    两者的区别很关键：dropped 里本来就没有正确片段 → 召回或切分的问题；
    dropped 里有但分数不够 → 阈值定高了。
    """
    try:
        pipe = get_pipeline()
        return pipe.debug_retrieval(req.file_hashes, req.question.strip(), req.top_k)
    except ServiceNotReady as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"检索失败：{exc}") from exc


@router.get("/documents/{file_hash}/chunks", summary="查看切分结果")
def list_chunks(file_hash: str, limit: int = 100, offset: int = 0):
    """列出该文档被切成了多少块、每块多长、来自第几页。

    只读，不会触发重建库。看这个能立刻判断：答案是不是被切成了半句、
    页眉有没有混进正文、块是不是碎得没法检索。
    """
    if not (0 < limit <= 500):
        raise HTTPException(status_code=400, detail="limit 需在 1~500 之间")
    try:
        mgr = get_ingestor().vector_store
        return mgr.list_chunks(file_hash, limit=limit, offset=offset)
    except ServiceNotReady as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"读取切分失败：{exc}") from exc


@router.get("/traces", summary="最近的调用链 span（读 runtime/traces.jsonl）")
def list_traces(limit: int = 400):
    """返回最近 N 条 span，供 /trace 页面渲染瀑布图。

    不引入 Collector：exporter 直接把 span 追加成一行 JSON，这里读文件尾部。
    limit 按**行**算而不是按 trace —— 一次问答 5 条、一次建库 4 条，
    400 行大约够看最近几十次交互，页面前端再按 trace_id 分组。

    追踪没开时返回 trace_file: null 和一句人话，而不是空数组 ——
    前端要能区分「还没跑过」和「追踪没开」，否则用户只会以为页面坏了。
    """
    if not (0 < limit <= 5000):
        raise HTTPException(status_code=400, detail="limit 需在 1~5000 之间")
    from config.setting import QaConfig
    from core.tracing import enabled

    cfg = QaConfig.load()
    path = cfg.otel_trace_file
    if not enabled():
        return {
            "trace_file": None,
            "enabled": False,
            "hint": "追踪未启用：设置 ENABLE_TRACING=1 后重启（start.bat 默认已开）",
            "spans": [],
        }
    if not os.path.exists(path):
        return {
            "trace_file": path,
            "enabled": True,
            "hint": "还没有 span：先去页面问一个问题，或传一份文档",
            "spans": [],
        }
    # 从文件尾部倒着读，避免大文件全量加载
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            block = min(size, 512 * 1024)
            fh.seek(size - block)
            tail = fh.read().decode("utf-8", errors="ignore")
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"读取 trace 文件失败：{exc}") from exc

    lines = [ln for ln in tail.splitlines() if ln.strip().startswith("{")]
    spans = []
    for ln in lines[-limit:]:
        try:
            spans.append(json.loads(ln))
        except json.JSONDecodeError:
            continue  # 正在写的最后一行可能不完整，跳过即可
    return {"trace_file": path, "enabled": True, "hint": "", "spans": spans}
