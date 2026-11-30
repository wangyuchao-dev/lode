"""任务查询：异步建库的状态接口。

上传接口在 async=true 时只返回 task_id（202），客户端靠这里轮询进度。
为什么不直接把结果塞进上传响应：建库要几十秒，HTTP 连接撑不住，
而且反向代理会先超时。详见 core/tasks.py 的说明。
"""

from fastapi import APIRouter, HTTPException, Query

from core.tasks import get_runner, task_view

router = APIRouter(prefix="/api", tags=["tasks"])


@router.get("/tasks/{task_id}", summary="查询任务状态")
def get_task(task_id: str):
    task = get_runner().get(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在（可能已被清理，或 task_id 写错）")
    return task_view(task)


@router.get("/tasks", summary="最近的任务列表")
def list_tasks(limit: int = Query(20, ge=1, le=100)):
    return {"items": [task_view(t) for t in get_runner().list(limit)]}
