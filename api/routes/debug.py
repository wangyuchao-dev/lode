"""检索调试与切分预览：回答「为什么答不出」这类问题。

对标 FastGPT 的「单点搜索测试」和 chunk 管理。
线上最常被问的两件事：
    「这份文档我记得写了，为什么它说没有？」
    「它到底切成了什么，答案是不是被切断了？」
这两个接口就是为回答这两句话准备的，不生成答案、不花生成的钱。
"""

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
