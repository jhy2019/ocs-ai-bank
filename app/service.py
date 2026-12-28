"""搜题编排：本地题库 → 模糊匹配 → AI 兜底 → 自动入库。"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

from .ai import AIClient, AIError
from .config import Settings
from .db import Database
from .matcher import MatchIndex
from .text import (
    build_key,
    infer_qtype,
    normalize_options,
    normalize_text,
    qtype_label,
    sanitize_answer,
)


@dataclass
class SearchQuery:
    title: str
    options_text: str = ""
    qtype: str = ""
    images: list[str] = field(default_factory=list)
    raw_qtype: str = ""


@dataclass
class Outcome:
    hit: bool = False
    question: str = ""
    answer: str = ""
    source: str = ""
    score: float = 0.0
    confidence: float = 0.0
    qtype: str = ""
    model: str = ""
    msg: str = ""
    error: str = ""
    latency_ms: int = 0
    ai_raw: str = ""
    ai_reason: str = ""
    saved_id: int | None = None
    qtype_label: str = ""
    candidates: list[dict] = field(default_factory=list)


class Searcher:
    def __init__(self, settings: Settings, db: Database, index: MatchIndex, ai: AIClient) -> None:
        self.settings = settings
        self.db = db
        self.index = index
        self.ai = ai

    async def search(self, query: SearchQuery) -> Outcome:
        started = time.perf_counter()
        try:
            outcome = await self._search(query)
        except Exception as exc:  # 任何异常都要变成一条可读的结果，不能让 OCS 拿 500
            outcome = Outcome(
                hit=False,
                question=(query.title or "").strip(),
                msg=f"服务内部错误：{exc}",
                error=repr(exc),
            )
        return self._finish(query, outcome, started)

    # ------------------------------------------------------------------

    async def _search(self, query: SearchQuery) -> Outcome:
        title = (query.title or "").strip()
        if not title:
            return Outcome(hit=False, msg="题目为空")

        qtype = infer_qtype(query.qtype, query.options_text)
        title_norm = normalize_text(title)
        options_norm = normalize_options(query.options_text)
        key = build_key(title, query.options_text, query.images)

        self.index.ensure(self.db)

        # 1. 精确命中（同一题干 + 同一组选项 + 同一组图片）
        exact = self.index.get(key) if key else None
        if exact is not None:
            self.db.bump_hit(exact.id)
            return Outcome(
                hit=True,
                question=exact.question,
                answer=exact.answer,
                source=exact.source or "bank",
                score=1.0,
                confidence=1.0,
                qtype=exact.qtype or qtype,
                msg="命中本地题库",
                candidates=[
                    {
                        "question": exact.question,
                        "answer": exact.answer,
                        "source": exact.source or "bank",
                        "score": 1.0,
                        "type": exact.qtype or qtype,
                    }
                ],
            )

        # 2. 模糊匹配（图片题不参与，避免把不同图片的题混在一起）
        if not query.images:
            matches = self.index.search(
                title_norm,
                options_norm,
                limit=max(1, self.settings.max_candidates),
                threshold=self.settings.candidate_threshold,
            )
            accepted = [(score, entry) for score, entry in matches if score >= self.settings.match_threshold]
            if accepted:
                best_score, best = accepted[0]
                self.db.bump_hit(best.id)
                candidates = [
                    {
                        "question": entry.question,
                        "answer": entry.answer,
                        "source": entry.source or "bank",
                        "score": round(score, 4),
                        "type": entry.qtype or qtype,
                    }
                    for score, entry in accepted[: max(1, self.settings.max_candidates)]
                ]
                return Outcome(
                    hit=True,
                    question=best.question,
                    answer=best.answer,
                    source=best.source or "bank",
                    score=best_score,
                    confidence=best_score,
                    qtype=best.qtype or qtype,
                    msg="命中本地题库",
                    candidates=candidates,
                )

        # 3. AI 兜底
        if not self.settings.ai_enabled:
            return Outcome(
                hit=False,
                question=title,
                qtype=qtype,
                msg="本地题库未命中，且未配置 AI（检查 .env 的 AI_API_KEY / AI_BASE_URL）",
            )

        try:
            result = await self.ai.ask(
                title=title,
                options_text=query.options_text,
                qtype=qtype,
                images=query.images,
            )
        except AIError as exc:
            return Outcome(
                hit=False,
                question=title,
                qtype=qtype,
                msg=f"AI 调用失败：{exc}",
                error=str(exc),
            )

        answer = sanitize_answer(result.raw_answer, qtype, query.options_text)
        if not answer:
            return Outcome(
                hit=False,
                question=title,
                qtype=qtype,
                msg="AI 没有给出可用答案",
                error="empty answer",
                ai_raw=result.raw_text,
            )

        # 4. AI 答案入库，下次同一道题直接命中
        #    图片题只有在开启图片解析时才入库，避免把"没看到图"的猜测缓存下来
        saved_id: int | None = None
        if self.settings.auto_save_ai and key and (not query.images or self.settings.ai_vision):
            saved_id, _ = self.db.upsert(
                question=title,
                norm=key,
                title_norm=title_norm,
                options_norm=options_norm,
                answer=answer,
                qtype=qtype,
                options=(query.options_text or "").strip(),
                source="ai",
                model=result.model,
                confidence=result.confidence,
                reason=result.reason,
                raw_output=result.raw_text,
                raw_qtype=query.raw_qtype,
                images=json.dumps(query.images or [], ensure_ascii=False) if query.images else "",
            )

        return Outcome(
            hit=True,
            question=title,
            answer=answer,
            source="ai",
            score=0.0,
            confidence=result.confidence,
            qtype=qtype,
            model=result.model,
            msg="AI 作答",
            ai_raw=result.raw_text,
            ai_reason=result.reason,
            saved_id=saved_id,
            qtype_label=qtype_label(qtype),
            candidates=[
                {
                    "question": title,
                    "answer": answer,
                    "source": "ai",
                    "score": round(result.confidence, 4),
                    "type": qtype,
                }
            ],
        )

    # ------------------------------------------------------------------

    def _finish(self, query: SearchQuery, outcome: Outcome, started: float) -> Outcome:
        outcome.qtype_label = qtype_label(outcome.qtype or query.qtype)
        outcome.latency_ms = int((time.perf_counter() - started) * 1000)
        try:
            self.db.log_query(
                question=outcome.question or query.title,
                hit=outcome.hit,
                source=outcome.source,
                score=outcome.score,
                answer=outcome.answer,
                latency_ms=outcome.latency_ms,
                error=outcome.error or ("" if outcome.hit else outcome.msg),
            )
        except Exception:
            pass
        return outcome
