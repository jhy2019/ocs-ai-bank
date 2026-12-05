"""SQLite 持久化：题库、调用日志。

单连接 + 线程锁：本服务是单进程本地工具，几千到几万条题足够用。
每次题库写入都会 version += 1，匹配索引据此判断是否重建。
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    question TEXT NOT NULL,
    norm TEXT NOT NULL,
    title_norm TEXT NOT NULL DEFAULT '',
    options_norm TEXT NOT NULL DEFAULT '',
    answer TEXT NOT NULL,
    qtype TEXT NOT NULL DEFAULT '',
    options TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'manual',
    model TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 1.0,
    hits INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_questions_norm ON questions (norm);
CREATE INDEX IF NOT EXISTS ix_questions_source ON questions (source);
CREATE INDEX IF NOT EXISTS ix_questions_title ON questions (title_norm);

CREATE TABLE IF NOT EXISTS logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    question TEXT NOT NULL DEFAULT '',
    hit INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT '',
    score REAL NOT NULL DEFAULT 0,
    answer TEXT NOT NULL DEFAULT '',
    latency_ms INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_logs_created ON logs (created_at);
"""

INSERT_SQL = """
INSERT INTO questions
    (question, norm, title_norm, options_norm, answer, qtype, options,
     source, model, confidence, hits, created_at, updated_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
"""

UPDATE_SQL = """
UPDATE questions
   SET question = ?, title_norm = ?, options_norm = ?, answer = ?, qtype = ?,
       options = ?, source = ?, model = ?, confidence = ?, updated_at = ?
 WHERE id = ?
"""


def now_text() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _escape_like(keyword: str) -> str:
    return keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class Database:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(SCHEMA)
        self._conn.commit()
        self.version = 1

    # ------------------------------------------------------------------ 基础

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    def count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS c FROM questions").fetchone()
        return int(row["c"])

    def all_rows(self) -> list[sqlite3.Row]:
        with self._lock:
            return list(
                self._conn.execute(
                    "SELECT id, question, norm, title_norm, options_norm, answer, qtype, source "
                    "FROM questions"
                )
            )

    # ------------------------------------------------------------------ 写入

    def upsert(self, *, question: str, norm: str, answer: str, title_norm: str = "",
               options_norm: str = "", qtype: str = "", options: str = "",
               source: str = "manual", model: str = "", confidence: float = 1.0) -> tuple[int, bool]:
        ts = now_text()
        with self._lock:
            row = self._conn.execute(
                "SELECT id, source FROM questions WHERE norm = ?", (norm,)
            ).fetchone()

            if row is not None:
                # AI 兜底答案不覆盖人工 / 导入的答案
                if source == "ai" and (row["source"] or "") != "ai":
                    return int(row["id"]), False
                with self._conn:
                    self._conn.execute(
                        UPDATE_SQL,
                        (
                            question, title_norm, options_norm, answer, qtype,
                            options, source, model, float(confidence), ts, int(row["id"]),
                        ),
                    )
                self.version += 1
                return int(row["id"]), False

            with self._conn:
                cursor = self._conn.execute(
                    INSERT_SQL,
                    (
                        question, norm, title_norm, options_norm, answer, qtype,
                        options, source, model, float(confidence), ts, ts,
                    ),
                )
            self.version += 1
            return int(cursor.lastrowid or 0), True

    def upsert_many(self, records: list[dict]) -> tuple[int, int]:
        """批量写入（导入用），一个事务内完成。"""
        added = updated = 0
        ts = now_text()
        with self._lock, self._conn:
            for record in records:
                row = self._conn.execute(
                    "SELECT id, source FROM questions WHERE norm = ?", (record["norm"],)
                ).fetchone()
                if row is not None:
                    if record.get("source") == "ai" and (row["source"] or "") != "ai":
                        continue
                    self._conn.execute(
                        UPDATE_SQL,
                        (
                            record["question"], record.get("title_norm", ""), record.get("options_norm", ""),
                            record["answer"], record.get("qtype", ""), record.get("options", ""),
                            record.get("source", "import"), record.get("model", ""),
                            float(record.get("confidence", 1.0)), ts, int(row["id"]),
                        ),
                    )
                    updated += 1
                else:
                    self._conn.execute(
                        INSERT_SQL,
                        (
                            record["question"], record["norm"], record.get("title_norm", ""),
                            record.get("options_norm", ""), record["answer"], record.get("qtype", ""),
                            record.get("options", ""), record.get("source", "import"),
                            record.get("model", ""), float(record.get("confidence", 1.0)), ts, ts,
                        ),
                    )
                    added += 1
            self.version += 1
        return added, updated

    def bump_hit(self, question_id: int) -> None:
        with self._lock, self._conn:
            self._conn.execute("UPDATE questions SET hits = hits + 1 WHERE id = ?", (question_id,))

    def delete(self, question_id: int) -> bool:
        with self._lock, self._conn:
            cursor = self._conn.execute("DELETE FROM questions WHERE id = ?", (question_id,))
        if cursor.rowcount:
            self.version += 1
            return True
        return False

    def delete_ai(self) -> int:
        with self._lock, self._conn:
            cursor = self._conn.execute("DELETE FROM questions WHERE source = 'ai'")
        self.version += 1
        return int(cursor.rowcount or 0)

    # ------------------------------------------------------------------ 查询

    def export_all(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT question, answer, qtype, options, source, model, confidence, hits, updated_at "
                "FROM questions ORDER BY id"
            ).fetchall()
        return [dict(row) for row in rows]

    def list_questions(self, page: int = 1, page_size: int = 20, keyword: str = "") -> dict:
        page = max(1, int(page))
        page_size = max(1, min(200, int(page_size)))
        keyword = (keyword or "").strip()

        where = ""
        params: list = []
        if keyword:
            where = "WHERE question LIKE ? ESCAPE '\\'"
            params.append(f"%{_escape_like(keyword)}%")

        with self._lock:
            total = self._conn.execute(
                f"SELECT COUNT(*) AS c FROM questions {where}", params
            ).fetchone()["c"]
            rows = self._conn.execute(
                "SELECT id, question, answer, qtype, options, source, model, confidence, hits, "
                f"created_at, updated_at FROM questions {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                [*params, page_size, (page - 1) * page_size],
            ).fetchall()

        return {
            "total": int(total),
            "page": page,
            "page_size": page_size,
            "pages": max(1, (int(total) + page_size - 1) // page_size),
            "items": [dict(row) for row in rows],
        }

    def stats(self) -> dict:
        today = datetime.now().strftime("%Y-%m-%d")
        with self._lock:
            total = self._conn.execute("SELECT COUNT(*) AS c FROM questions").fetchone()["c"]
            sources = {
                (row["source"] or "manual"): int(row["c"])
                for row in self._conn.execute(
                    "SELECT source, COUNT(*) AS c FROM questions GROUP BY source"
                )
            }
            queries = self._conn.execute(
                "SELECT COUNT(*) AS c FROM logs WHERE created_at >= ?", (today,)
            ).fetchone()["c"]
            hits = self._conn.execute(
                "SELECT COUNT(*) AS c FROM logs WHERE created_at >= ? AND hit = 1", (today,)
            ).fetchone()["c"]
            bank_hits = self._conn.execute(
                "SELECT COUNT(*) AS c FROM logs WHERE created_at >= ? AND source = 'bank'", (today,)
            ).fetchone()["c"]
            ai_answers = self._conn.execute(
                "SELECT COUNT(*) AS c FROM logs WHERE created_at >= ? AND source = 'ai'", (today,)
            ).fetchone()["c"]

        return {
            "bank_size": int(total),
            "sources": sources,
            "today": {
                "queries": int(queries),
                "hits": int(hits),
                "bank_hits": int(bank_hits),
                "ai_answers": int(ai_answers),
            },
        }

    # ------------------------------------------------------------------ 日志

    def log_query(self, *, question: str = "", hit: bool = False, source: str = "",
                  score: float = 0.0, answer: str = "", latency_ms: int = 0,
                  error: str = "") -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO logs (question, hit, source, score, answer, latency_ms, error, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(question or "")[:500],
                    1 if hit else 0,
                    str(source or "")[:20],
                    float(score or 0.0),
                    str(answer or "")[:500],
                    int(latency_ms or 0),
                    str(error or "")[:500],
                    now_text(),
                ),
            )

    def recent_logs(self, limit: int = 50) -> list[dict]:
        limit = max(1, min(500, int(limit)))
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, question, hit, source, score, answer, latency_ms, error, created_at "
                "FROM logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def clear_logs(self) -> int:
        with self._lock, self._conn:
            cursor = self._conn.execute("DELETE FROM logs")
        return int(cursor.rowcount or 0)
