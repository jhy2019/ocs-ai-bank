"""SQLite 持久化：题库、调用日志。

单连接 + 线程锁：本服务是单进程本地工具，几千到几万条题足够用。
每次题库写入都会 version += 1，匹配索引据此判断是否重建。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

from .text import build_key, normalize_options, normalize_qtype, normalize_text, qtype_label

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
    reason TEXT NOT NULL DEFAULT '',
    raw_output TEXT NOT NULL DEFAULT '',
    raw_qtype TEXT NOT NULL DEFAULT '',
    images TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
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

QUESTION_COLUMNS = (
    "id, question, norm, title_norm, options_norm, answer, qtype, options, "
    "source, model, confidence, hits, reason, raw_output, raw_qtype, images, note, "
    "created_at, updated_at"
)

INSERT_SQL = """
INSERT INTO questions
    (question, norm, title_norm, options_norm, answer, qtype, options,
     source, model, confidence, hits, reason, raw_output, raw_qtype, images, note,
     created_at, updated_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)
"""

UPDATE_SQL = """
UPDATE questions
   SET question = ?, norm = ?, title_norm = ?, options_norm = ?, answer = ?, qtype = ?,
       options = ?, source = ?, model = ?, confidence = ?,
       reason = ?, raw_output = ?, raw_qtype = ?, images = ?, note = ?, updated_at = ?
 WHERE id = ?
"""

SORT_SQL = {
    "updated_desc": "updated_at DESC, id DESC",
    "created_desc": "created_at DESC, id DESC",
    "hits_desc": "hits DESC, id DESC",
    "id_desc": "id DESC",
    "id_asc": "id ASC",
}

MIGRATION_COLUMNS = (
    ("reason", "TEXT NOT NULL DEFAULT ''"),
    ("raw_output", "TEXT NOT NULL DEFAULT ''"),
    ("raw_qtype", "TEXT NOT NULL DEFAULT ''"),
    ("images", "TEXT NOT NULL DEFAULT ''"),
    ("note", "TEXT NOT NULL DEFAULT ''"),
)


class QuestionConflictError(ValueError):
    """题库唯一键冲突（归一化题干 + 选项 + 图片相同）。"""


def now_text() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _escape_like(keyword: str) -> str:
    return keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def parse_images(value) -> list[str]:
    """把 images 字段（列表或 JSON 字符串）解析成字符串列表。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        raw_items = list(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            parsed = text
        if isinstance(parsed, (list, tuple)):
            raw_items = list(parsed)
        elif parsed is None:
            return []
        else:
            raw_items = [parsed]
    else:
        return []

    result: list[str] = []
    for item in raw_items:
        if isinstance(item, (dict, list, tuple)):
            continue
        text = str(item or "").strip()
        if text:
            result.append(text)
    return result


def images_to_json(value) -> str:
    items = parse_images(value)
    return json.dumps(items, ensure_ascii=False) if items else ""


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
        self._migrate()
        self._conn.commit()
        self.version = 1

    def _migrate(self) -> None:
        """旧库增量升级：只添加缺失列，不重建表、不丢数据。"""
        existing = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(questions)").fetchall()
        }
        for name, ddl in MIGRATION_COLUMNS:
            if name not in existing:
                self._conn.execute(f"ALTER TABLE questions ADD COLUMN {name} {ddl}")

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
               source: str = "manual", model: str = "", confidence: float = 1.0,
               reason: str = "", raw_output: str = "", raw_qtype: str = "",
               images: str = "", note: str = "") -> tuple[int, bool]:
        ts = now_text()
        images_json = images_to_json(images)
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
                            question, norm, title_norm, options_norm, answer, qtype,
                            options, source, model, float(confidence),
                            reason, raw_output, raw_qtype, images_json, note,
                            ts, int(row["id"]),
                        ),
                    )
                self.version += 1
                return int(row["id"]), False

            with self._conn:
                cursor = self._conn.execute(
                    INSERT_SQL,
                    (
                        question, norm, title_norm, options_norm, answer, qtype,
                        options, source, model, float(confidence),
                        reason, raw_output, raw_qtype, images_json, note,
                        ts, ts,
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
                images_json = images_to_json(record.get("images", ""))
                reason = str(record.get("reason", "") or "")
                raw_output = str(record.get("raw_output", "") or "")
                raw_qtype = str(record.get("raw_qtype", "") or "")
                note = str(record.get("note", "") or "")
                if row is not None:
                    if record.get("source") == "ai" and (row["source"] or "") != "ai":
                        continue
                    self._conn.execute(
                        UPDATE_SQL,
                        (
                            record["question"], record["norm"], record.get("title_norm", ""),
                            record.get("options_norm", ""), record["answer"],
                            record.get("qtype", ""), record.get("options", ""),
                            record.get("source", "import"), record.get("model", ""),
                            float(record.get("confidence", 1.0)),
                            reason, raw_output, raw_qtype, images_json, note,
                            ts, int(row["id"]),
                        ),
                    )
                    updated += 1
                else:
                    self._conn.execute(
                        INSERT_SQL,
                        (
                            record["question"], record["norm"], record.get("title_norm", ""),
                            record.get("options_norm", ""), record["answer"],
                            record.get("qtype", ""), record.get("options", ""),
                            record.get("source", "import"), record.get("model", ""),
                            float(record.get("confidence", 1.0)),
                            reason, raw_output, raw_qtype, images_json, note,
                            ts, ts,
                        ),
                    )
                    added += 1
            self.version += 1
        return added, updated

    def update_question(self, qid: int, fields: dict) -> dict | None:
        """编辑单题：重算归一化键并递增 version，冲突抛 QuestionConflictError。"""
        if not isinstance(fields, dict):
            raise ValueError("更新内容必须是对象")

        with self._lock:
            row = self._conn.execute(
                f"SELECT {QUESTION_COLUMNS} FROM questions WHERE id = ?", (int(qid),)
            ).fetchone()
            if row is None:
                return None
            current = dict(row)

            def pick(key: str, default):
                value = fields.get(key)
                return default if value is None else value

            question = str(pick("question", current["question"])).strip()
            answer = str(pick("answer", current["answer"])).strip()
            if not question:
                raise ValueError("题干不能为空")
            if not answer:
                raise ValueError("答案不能为空")

            options_value = pick("options", current["options"])
            if isinstance(options_value, (list, tuple)):
                options_text = "\n".join(str(item) for item in options_value).strip()
            else:
                options_text = str(options_value or "").strip()

            if "qtype" in fields:
                qtype = normalize_qtype(fields.get("qtype"))
            else:
                qtype = current.get("qtype") or ""

            raw_qtype = str(pick("raw_qtype", current.get("raw_qtype") or "")).strip()
            source = str(pick("source", current.get("source") or "manual")).strip().lower()
            if source not in {"ai", "import", "manual"}:
                raise ValueError("source 仅支持 ai / import / manual")
            model = str(pick("model", current.get("model") or "")).strip()
            confidence_value = pick("confidence", current.get("confidence", 1.0))
            try:
                confidence = float(confidence_value)
            except (TypeError, ValueError) as exc:
                raise ValueError("confidence 必须是数字") from exc

            reason = str(pick("reason", current.get("reason") or ""))
            raw_output = str(pick("raw_output", current.get("raw_output") or ""))
            note = str(pick("note", current.get("note") or ""))

            if "images" in fields:
                images_list = parse_images(fields.get("images"))
                images_json = images_to_json(images_list)
            else:
                images_json = current.get("images") or ""
                images_list = parse_images(images_json)

            title_norm = normalize_text(question)
            options_norm = normalize_options(options_text)
            norm = build_key(question, options_text, images_list)
            if not norm:
                raise ValueError("题目归一化后为空，无法入库")

            conflict = self._conn.execute(
                "SELECT id FROM questions WHERE norm = ? AND id != ?", (norm, int(qid))
            ).fetchone()
            if conflict is not None:
                raise QuestionConflictError("与已有题目重复：归一化题干、选项和图片均相同")

            ts = now_text()
            try:
                with self._conn:
                    self._conn.execute(
                        UPDATE_SQL,
                        (
                            question, norm, title_norm, options_norm, answer, qtype,
                            options_text, source, model, confidence,
                            reason, raw_output, raw_qtype, images_json, note,
                            ts, int(qid),
                        ),
                    )
            except sqlite3.IntegrityError as exc:
                raise QuestionConflictError("与已有题目重复：归一化题干、选项和图片均相同") from exc

            self.version += 1
            return self.get_question(int(qid))

    def get_question(self, qid: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                f"SELECT {QUESTION_COLUMNS} FROM questions WHERE id = ?", (int(qid),)
            ).fetchone()
        if row is None:
            return None
        data = dict(row)
        raw_images = data.get("images") or ""
        data["images"] = parse_images(raw_images)
        data["images_json"] = raw_images
        data["qtype_label"] = qtype_label(data.get("qtype") or "")
        data["has_reason"] = bool((data.get("reason") or "").strip())
        data["has_images"] = bool(data["images"])
        return data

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
                "SELECT id, question, answer, qtype, raw_qtype, options, source, model, "
                "confidence, hits, reason, raw_output, images, note, created_at, updated_at "
                "FROM questions ORDER BY id"
            ).fetchall()
        items: list[dict] = []
        for row in rows:
            item = dict(row)
            item["images"] = parse_images(item.get("images") or "")
            item["qtype_label"] = qtype_label(item.get("qtype") or "")
            item["has_reason"] = bool((item.get("reason") or "").strip())
            item["has_images"] = bool(item["images"])
            items.append(item)
        return items

    def list_questions(self, page: int = 1, page_size: int = 50, keyword: str = "",
                       q: str = "", qtype: str = "", source: str = "",
                       sort: str = "updated_desc") -> dict:
        try:
            page = max(1, int(page))
        except (TypeError, ValueError):
            page = 1
        try:
            page_size = max(1, min(500, int(page_size)))
        except (TypeError, ValueError):
            page_size = 50

        keyword_text = (q if q is not None and str(q).strip() else keyword or "").strip()

        clauses: list[str] = []
        params: list = []
        if keyword_text:
            like = f"%{_escape_like(keyword_text)}%"
            clauses.append(
                "(question LIKE ? ESCAPE '\\' OR options LIKE ? ESCAPE '\\' "
                "OR answer LIKE ? ESCAPE '\\' OR reason LIKE ? ESCAPE '\\' "
                "OR note LIKE ? ESCAPE '\\')"
            )
            params.extend([like, like, like, like, like])

        qtype_filter = str(qtype or "").strip().lower()
        if qtype_filter and qtype_filter != "all":
            if qtype_filter == "empty":
                clauses.append("(qtype IS NULL OR qtype = '')")
            else:
                normalized = normalize_qtype(qtype_filter)
                if normalized:
                    clauses.append("qtype = ?")
                    params.append(normalized)

        source_filter = str(source or "").strip().lower()
        if source_filter and source_filter != "all" and source_filter in {"ai", "import", "manual"}:
            clauses.append("source = ?")
            params.append(source_filter)

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        order_by = SORT_SQL.get(str(sort or "").strip(), SORT_SQL["updated_desc"])

        with self._lock:
            total = self._conn.execute(
                f"SELECT COUNT(*) AS c FROM questions {where}", params
            ).fetchone()["c"]
            rows = self._conn.execute(
                "SELECT id, question, answer, qtype, options, source, model, confidence, hits, "
                "reason, raw_qtype, note, images, created_at, updated_at "
                f"FROM questions {where} ORDER BY {order_by} LIMIT ? OFFSET ?",
                [*params, page_size, (page - 1) * page_size],
            ).fetchall()

        items: list[dict] = []
        for row in rows:
            item = dict(row)
            raw_images = item.pop("images", "") or ""
            item["has_images"] = bool(parse_images(raw_images))
            item["has_reason"] = bool((item.get("reason") or "").strip())
            item["qtype_label"] = qtype_label(item.get("qtype") or "")
            items.append(item)

        return {
            "total": int(total),
            "page": page,
            "page_size": page_size,
            "pages": max(1, (int(total) + page_size - 1) // page_size),
            "q": keyword_text,
            "qtype": qtype_filter,
            "source": source_filter,
            "sort": order_by,
            "items": items,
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
