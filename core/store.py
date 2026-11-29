"""状态存储：任务表与 LLM 调用记录。

为什么不塞进 agent/persistence.py：
    那个文件管的是「对话记忆」（消息 / 事实 / 摘要），生命周期跟着会话；
    这里管的是「系统运行状态」（异步任务、模型调用账单），生命周期跟着进程与运维。
    两类数据的读写模式也不同：记忆是每轮问答都写，任务和账单是低频写、按时间查。
    分开放，各自的表结构和索引才不会互相牵制。

为什么用 SQLite 而不是内存 dict：
    进程重启后内存里的任务就没了。用户拿到 task_id 再查却查不到，是最难排查的一类问题
    —— 到底是失败了还是从来没收到？落在磁盘上，至少能明确回答「这个任务被中断了」。
    单实例够用；多实例要换 Redis 或 PG，接口保持不变。

迁移：
    用 schema_version 表记录已应用的版本，启动时只跑没跑过的。
    没有迁移的表结构早晚出问题：加一个字段，老库没有，读取直接抛异常。
"""

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

# 迁移列表：(版本号, 说明, 执行函数)，版本号必须递增，只追加不改旧的
MIGRATIONS: list[tuple] = []


def _migration(version: int, desc: str):
    def deco(fn):
        MIGRATIONS.append((version, desc, fn))
        return fn

    return deco


@_migration(1, "任务表 tasks + LLM 调用记录 llm_calls")
def _m1(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS tasks (
            id          TEXT PRIMARY KEY,
            kind        TEXT NOT NULL,
            status      TEXT NOT NULL,      -- pending / running / succeeded / failed / interrupted
            payload     TEXT,               -- 入参（JSON）
            result      TEXT,               -- 结果（JSON）
            error       TEXT,
            created_at  REAL NOT NULL,
            started_at  REAL,
            finished_at REAL
        );
        CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);

        CREATE TABLE IF NOT EXISTS llm_calls (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            ts           REAL NOT NULL,
            step         TEXT NOT NULL,     -- intent / rewrite / answer / summary
            model        TEXT NOT NULL,
            session_id   TEXT,
            latency_ms   REAL NOT NULL,
            prompt_chars INTEGER NOT NULL DEFAULT 0,
            output_chars INTEGER NOT NULL DEFAULT 0,
            ok           INTEGER NOT NULL DEFAULT 1,
            error        TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_llm_ts ON llm_calls(ts DESC);
        CREATE INDEX IF NOT EXISTS idx_llm_step ON llm_calls(step, ts DESC);
        """
    )


class StateStore:
    def __init__(self, path: str) -> None:
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._migrate()

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _migrate(self) -> None:
        with self._conn() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_version ("
                "version INTEGER PRIMARY KEY, applied_at REAL NOT NULL, desc TEXT)"
            )
            applied = {r["version"] for r in conn.execute("SELECT version FROM schema_version")}
            for version, desc, fn in sorted(MIGRATIONS, key=lambda x: x[0]):
                if version in applied:
                    continue
                fn(conn)
                conn.execute(
                    "INSERT INTO schema_version(version, applied_at, desc) VALUES (?,?,?)",
                    (version, time.time(), desc),
                )

    # ---------------- 任务 ----------------

    def create_task(self, task_id: str, kind: str, payload: dict) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO tasks(id, kind, status, payload, created_at) VALUES (?,?,?,?,?)",
                (task_id, kind, "pending", json.dumps(payload, ensure_ascii=False), time.time()),
            )

    def mark_running(self, task_id: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE tasks SET status='running', started_at=? WHERE id=?",
                (time.time(), task_id),
            )

    def mark_done(self, task_id: str, result: dict | None = None) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE tasks SET status='succeeded', result=?, finished_at=? WHERE id=?",
                (json.dumps(result or {}, ensure_ascii=False), time.time(), task_id),
            )

    def mark_failed(self, task_id: str, error: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE tasks SET status='failed', error=?, finished_at=? WHERE id=?",
                (error[:2000], time.time(), task_id),
            )

    def get_task(self, task_id: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            return None
        return self._task_row(row)

    def list_tasks(self, limit: int = 20) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._task_row(r) for r in rows]

    def fail_stale_tasks(self) -> int:
        """把上次进程留下的 running 任务标成 interrupted。

        不这么做的话，重启后用户查到的永远是「运行中」，永远等不到结果。
        """
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE tasks SET status='interrupted', error='进程重启，任务中断', finished_at=? "
                "WHERE status IN ('pending','running')",
                (time.time(),),
            )
            return cur.rowcount

    @staticmethod
    def _task_row(row: sqlite3.Row) -> dict:
        def _load(raw):
            try:
                return json.loads(raw) if raw else None
            except (TypeError, ValueError):
                return raw

        return {
            "id": row["id"],
            "kind": row["kind"],
            "status": row["status"],
            "payload": _load(row["payload"]),
            "result": _load(row["result"]),
            "error": row["error"],
            "created_at": row["created_at"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
        }

    # ---------------- LLM 调用 ----------------

    def record_llm_call(
        self,
        *,
        step: str,
        model: str,
        latency_ms: float,
        session_id: str | None = None,
        prompt_chars: int = 0,
        output_chars: int = 0,
        ok: bool = True,
        error: str = "",
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO llm_calls(ts, step, model, session_id, latency_ms, "
                "prompt_chars, output_chars, ok, error) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    time.time(),
                    step,
                    model,
                    session_id,
                    latency_ms,
                    prompt_chars,
                    output_chars,
                    1 if ok else 0,
                    error[:500],
                ),
            )

    def llm_stats(self, days: int = 7) -> dict:
        """按步骤汇总：调用次数、失败数、平均与 P95 延迟、字符量。

        只给字符量不给 token：token 数依赖具体模型的分词器，这里按字符粗估，
        标成 chars 而不是 tokens，避免让人误以为是账单上的那个数。
        """
        since = time.time() - days * 86400
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT step, model, latency_ms, prompt_chars, output_chars, ok "
                "FROM llm_calls WHERE ts >= ?",
                (since,),
            ).fetchall()

        by_step: dict[str, dict] = {}
        for r in rows:
            key = r["step"]
            item = by_step.setdefault(
                key,
                {
                    "calls": 0,
                    "failed": 0,
                    "latency_ms": [],
                    "prompt_chars": 0,
                    "output_chars": 0,
                    "model": r["model"],
                },
            )
            item["calls"] += 1
            if not r["ok"]:
                item["failed"] += 1
            item["latency_ms"].append(r["latency_ms"])
            item["prompt_chars"] += r["prompt_chars"]
            item["output_chars"] += r["output_chars"]

        summary = {}
        for step, item in by_step.items():
            lat = sorted(item["latency_ms"])
            n = len(lat)
            summary[step] = {
                "calls": item["calls"],
                "failed": item["failed"],
                "avg_latency_ms": round(sum(lat) / n, 1),
                "p95_latency_ms": round(lat[min(n - 1, int(0.95 * (n - 1)))], 1),
                "prompt_chars": item["prompt_chars"],
                "output_chars": item["output_chars"],
                "model": item["model"],
            }

        return {
            "window_days": days,
            "total_calls": sum(v["calls"] for v in summary.values()),
            "total_failed": sum(v["failed"] for v in summary.values()),
            "by_step": summary,
        }


_store: StateStore | None = None


def get_store() -> StateStore:
    global _store
    if _store is None:
        from config.setting import QaConfig

        cfg = QaConfig()
        # 与记忆库同目录，便于一起备份
        path = str(Path(cfg.memory_db_path).parent / "state.db")
        _store = StateStore(path)
    return _store


def set_store(path: str) -> StateStore:
    """测试用：换一个库文件。"""
    global _store
    _store = StateStore(path)
    return _store
