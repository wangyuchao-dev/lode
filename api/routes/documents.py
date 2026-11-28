"""文档路由：上传 → 切分入库 → 绑定到会话，以及查询/解绑已绑定文档。

上传是离线动作（几秒到几十秒），所以和在线问答拆开成两个接口。"""

import logging
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile

from api.deps import ServiceNotReady, get_agent, get_ingestor
from api.schemas import DocumentUploadResponse
from config.setting import QaConfig
from core.metrics import metrics
from indexing.hash_calculate import HashCalculate
from indexing.indexing_pipeline import IngestionRejected

log = logging.getLogger("api.documents")

router = APIRouter(prefix="/api", tags=["documents"])


def _agent():
    """取 Agent；依赖没配好时给 503 + 能照着做的提示，而不是 500 堆栈。"""
    try:
        return get_agent()
    except ServiceNotReady as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _ingestor():
    try:
        return get_ingestor()
    except ServiceNotReady as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


UPLOAD_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "uploads"
)
os.makedirs(UPLOAD_DIR, exist_ok=True)

_CHUNK = 1024 * 1024  # 1MB 一块，避免把整个文件读进内存
_SAFE_NAME = re.compile(r"[^\w\u4e00-\u9fff.\- ()（）\[\]]")


def _safe_filename(name: str) -> str:
    """把上传的文件名收敛成一个安全的本地文件名。

    要防的三件事：
      · 路径穿越（../../etc/passwd、Windows 的反斜杠）—— 先只取最后一段；
      · 控制字符与特殊符号 —— 白名单替换，只留中英文数字和几个常见标点；
      · 超长文件名 —— 截断到 120 字符，避免超过文件系统上限（255 字节）。
    注意不能直接删掉开头的点就完事：``.env`` 这类隐藏文件名也要挡。
    """
    base = os.path.basename((name or "").replace("\\", "/"))
    base = _SAFE_NAME.sub("_", base).strip(" .")
    if not base:
        base = "upload.pdf"
    if not base.lower().endswith(".pdf"):
        base += ".pdf"
    return base[-120:]


def _save_upload(file: UploadFile, max_mb: int) -> tuple[str, int]:
    """分块落盘，边写边计数。

    为什么不能直接用 copyfileobj：它不看大小，一个 2GB 的文件能把磁盘和内存
    一起打满。这里每写一块就检查累计大小，超限立刻停下并删掉半截文件 ——
    留下半截文件比不留更糟，下次同名上传会被它覆盖出奇怪的结果。
    """
    if not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="目前只支持 PDF 格式")

    safe_name = _safe_filename(file.filename)
    dest = os.path.join(UPLOAD_DIR, safe_name)
    limit = max(1, max_mb) * 1024 * 1024
    size = 0

    try:
        with open(dest, "wb") as f:
            while True:
                chunk = file.file.read(_CHUNK)
                if not chunk:
                    break
                size += len(chunk)
                if size > limit:
                    raise HTTPException(
                        status_code=413,
                        detail=f"文件超过 {max_mb}MB 上限，请拆分后再上传",
                    )
                f.write(chunk)
    except HTTPException:
        _remove_quietly(dest)
        raise
    except Exception as e:
        _remove_quietly(dest)
        raise HTTPException(status_code=500, detail=f"保存文件失败：{e}") from e

    if size == 0:
        _remove_quietly(dest)
        raise HTTPException(status_code=400, detail="上传的文件是空的")

    return safe_name, size


def _remove_quietly(path: str) -> None:
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass  # 清理失败不影响主流程，日志里已经有原始错误


@router.post("/documents", response_model=DocumentUploadResponse)
async def upload_document(
    request: Request,
    session_id: str = Form(...),
    file: UploadFile = File(...),
):
    """
    上传文档 → 切分入库 → 绑定到当前会话

    对应架构图里的「POST /api/documents，multipart 上传 PDF → 建索引」
    """
    cfg = QaConfig.load()

    # 先看 Content-Length 快速拒绝：不用把 2GB 读完才知道超限。
    # 注意这只是「早退优化」，不是安全边界 —— 这个头可以伪造，
    # 真正的限制在 _save_upload 里边写边计数。
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > (cfg.max_upload_mb + 1) * 1024 * 1024:
        raise HTTPException(
            status_code=413,
            detail=f"文件超过 {cfg.max_upload_mb}MB 上限，请拆分后再上传",
        )

    safe_name, size = _save_upload(file, cfg.max_upload_mb)
    dest = os.path.join(UPLOAD_DIR, safe_name)
    log.info("收到上传文件 name=%s size=%dKB", safe_name, size // 1024)

    try:
        # 算指纹 → 入库（已入过库的会跳过向量化）
        file_hash = HashCalculate().compute_hash_from_file(dest)
        _ingestor().build_from_source(dest)
    except IngestionRejected as e:
        # 文档本身不合格（扫描件/加密/几乎没文字）：400 让用户换文件，
        # 用 500 会让人以为是服务挂了，反复重试同一份坏文件
        metrics.incr("ingest_rejected")
        raise HTTPException(status_code=400, detail=f"文档无法入库：{e}") from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"入库失败：{e}") from e

    _agent().bind_document(session_id, file_hash)
    bound = _agent().get_bound_documents(session_id)

    return DocumentUploadResponse(
        file_hash=file_hash,
        filename=safe_name,
        bound_count=len(bound),
        message=f"上传成功，当前会话共 {len(bound)} 份文档，可以开始提问了",
    )


@router.get("/documents")
def list_documents(session_id: str):
    """
    查当前会话已绑定了哪些文档。

    多文档检索上线后，前端需要知道「这次会话到底传了几份」，
    否则用户不清楚自己的问题会被哪些文档覆盖。
    """
    bound = _agent().get_bound_documents(session_id)
    return {"session_id": session_id, "count": len(bound), "file_hashes": bound}


@router.delete("/documents")
def unbind_documents(session_id: str):
    """解绑本会话的全部文档（保留对话记忆）"""
    _agent().unbind_documents(session_id)
    return {"session_id": session_id, "count": 0, "file_hashes": []}
