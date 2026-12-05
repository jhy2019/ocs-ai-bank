"""题库导入。

支持三种输入：
1. JSON 数组：[{"question": "...", "answer": "A", "options": "...", "type": "single"}, ...]
2. JSON 二维数组：[["题目", "答案"], ...]
3. 每行一条文本：题目----答案（也接受 Tab / ==== 分隔，第三列可放选项）
"""

from __future__ import annotations

import json

from .db import Database
from .text import build_key, normalize_options, normalize_qtype, normalize_text

MAX_ITEMS = 50000


def parse_import(raw: str) -> list[dict]:
    text = (raw or "").strip()
    if not text:
        return []

    if text[0] in "[{":
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            data = None
        if data is not None:
            return _from_json(data)

    return _from_lines(text)


def _from_json(data) -> list[dict]:
    if isinstance(data, dict):
        found = None
        for key in ("items", "questions", "data", "list"):
            value = data.get(key)
            if isinstance(value, list):
                found = value
                break
        data = found

    if not isinstance(data, list):
        return []

    items: list[dict] = []
    for entry in data[:MAX_ITEMS]:
        item = _normalize_item(entry)
        if item:
            items.append(item)
    return items


def _normalize_item(entry) -> dict | None:
    if isinstance(entry, (list, tuple)):
        if len(entry) < 2:
            return None
        return {
            "question": str(entry[0]),
            "answer": str(entry[1]),
            "options": str(entry[2]) if len(entry) > 2 and entry[2] is not None else "",
            "type": str(entry[3]) if len(entry) > 3 and entry[3] is not None else "",
        }

    if isinstance(entry, dict):
        question = (
            entry.get("question")
            or entry.get("title")
            or entry.get("题目")
            or entry.get("q")
            or ""
        )
        answer = entry.get("answer")
        if answer is None:
            answer = entry.get("答案")
        if answer is None:
            answer = entry.get("a")
        if answer is None:
            return None

        if isinstance(answer, (list, tuple)):
            answer = "|".join(str(item) for item in answer)

        options = entry.get("options") or entry.get("选项") or ""
        if isinstance(options, (list, tuple)):
            options = "\n".join(str(item) for item in options)

        return {
            "question": str(question),
            "answer": str(answer),
            "options": str(options),
            "type": str(entry.get("type") or entry.get("qtype") or entry.get("题型") or ""),
        }

    return None


def _from_lines(text: str) -> list[dict]:
    items: list[dict] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue

        parts = None
        for separator in ("----", "\t", "===="):
            if separator in line:
                parts = [part.strip() for part in line.split(separator)]
                break
        if not parts or len(parts) < 2:
            continue

        items.append(
            {
                "question": parts[0],
                "answer": parts[1],
                "options": parts[2] if len(parts) > 2 else "",
                "type": "",
            }
        )
        if len(items) >= MAX_ITEMS:
            break
    return items


def import_into(db: Database, raw: str) -> dict:
    parsed = parse_import(raw)

    records: list[dict] = []
    skipped = 0
    for item in parsed:
        question = str(item.get("question") or "").strip()
        answer = str(item.get("answer") or "").strip()
        if not question or not answer:
            skipped += 1
            continue

        options = item.get("options") or ""
        options_text = options if isinstance(options, str) else "\n".join(str(x) for x in options)
        options_text = options_text.strip()

        key = build_key(question, options_text)
        if not key:
            skipped += 1
            continue

        records.append(
            {
                "question": question,
                "norm": key,
                "title_norm": normalize_text(question),
                "options_norm": normalize_options(options_text),
                "answer": answer,
                "qtype": normalize_qtype(item.get("type") or ""),
                "options": options_text,
                "source": "import",
                "model": "",
                "confidence": 1.0,
            }
        )

    added, updated = db.upsert_many(records)
    return {
        "parsed": len(parsed),
        "added": added,
        "updated": updated,
        "skipped": skipped,
        "bank_size": db.count(),
    }
