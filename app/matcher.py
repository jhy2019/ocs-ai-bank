"""内存匹配索引。

题库规模在几万条以内时，直接常驻内存最省事：
- 精确命中：norm 字典 O(1)；
- 模糊命中：先按 bigram 重合度粗排（便宜），再对前 120 条算完整相似度（较贵）。

索引通过 db.version 判断是否需要重建，写入题库后自动失效。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

from .db import Database
from .text import bigrams, similarity

COARSE_LIMIT = 150


@dataclass(frozen=True)
class Entry:
    id: int
    question: str
    norm: str
    title_norm: str
    options_norm: str
    answer: str
    qtype: str
    source: str
    grams: frozenset[str]


class MatchIndex:
    def __init__(self) -> None:
        self._entries: list[Entry] = []
        self._exact: dict[str, Entry] = {}
        self._version = -1
        self._lock = threading.Lock()

    @property
    def size(self) -> int:
        return len(self._entries)

    # ------------------------------------------------------------------ 构建

    def ensure(self, db: Database) -> None:
        if self._version == db.version:
            return

        with self._lock:
            if self._version == db.version:
                return

            entries: list[Entry] = []
            exact: dict[str, Entry] = {}
            for row in db.all_rows():
                norm = (row["norm"] or "").strip()
                if not norm:
                    continue
                title_norm = (row["title_norm"] or norm).strip()
                entry = Entry(
                    id=int(row["id"]),
                    question=row["question"] or "",
                    norm=norm,
                    title_norm=title_norm,
                    options_norm=row["options_norm"] or "",
                    answer=row["answer"] or "",
                    qtype=row["qtype"] or "",
                    source=row["source"] or "manual",
                    grams=bigrams(title_norm),
                )
                entries.append(entry)
                exact[norm] = entry

            self._entries = entries
            self._exact = exact
            self._version = db.version

    # ------------------------------------------------------------------ 查询

    def get(self, norm: str) -> Entry | None:
        return self._exact.get(norm)

    def search(self, title_norm: str, options_norm: str = "",
               limit: int = 3, threshold: float = 0.55) -> list[tuple[float, Entry]]:
        if not title_norm or not self._entries:
            return []

        query_grams = bigrams(title_norm)
        query_size = len(query_grams) or 1

        coarse: list[tuple[float, Entry]] = []
        for entry in self._entries:
            if not entry.grams:
                continue
            overlap = len(query_grams & entry.grams)
            if overlap == 0:
                continue
            dice = 2.0 * overlap / (query_size + len(entry.grams))
            coarse.append((dice, entry))

        if not coarse:
            return []

        coarse.sort(key=lambda item: item[0], reverse=True)
        scored: list[tuple[float, Entry]] = []
        for _, entry in coarse[:COARSE_LIMIT]:
            score = self._score(title_norm, options_norm, entry)
            if score >= threshold:
                scored.append((score, entry))

        scored.sort(key=lambda item: item[0], reverse=True)

        # 同一答案只保留分数最高的一条，避免返回重复候选
        unique: list[tuple[float, Entry]] = []
        seen: set[tuple[str, str]] = set()
        for score, entry in scored:
            marker = (entry.answer, entry.qtype)
            if marker in seen:
                continue
            seen.add(marker)
            unique.append((score, entry))
            if len(unique) >= max(1, limit):
                break
        return unique

    @staticmethod
    def _score(title_norm: str, options_norm: str, entry: Entry) -> float:
        title_score = similarity(title_norm, entry.title_norm)

        # 两边都有选项时把选项也算进去：同样的题干、不同的选项，很可能是另一道题
        if options_norm and entry.options_norm:
            option_score = similarity(options_norm, entry.options_norm)
            return 0.72 * title_score + 0.28 * option_score

        return title_score
