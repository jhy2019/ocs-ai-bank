"""FastAPI 入口：OCS 适配接口 + 管理接口 + 内置管理页。"""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from . import __version__
from .ai import AIClient, AIError
from .config import (
    ENV_PATH,
    Settings,
    load_settings,
    reload_ai_settings,
    resolve_ai_enabled,
    save_env,
)
from .db import Database, QuestionConflictError, parse_images
from .importer import import_into
from .matcher import MatchIndex
from .ocs import build_ocs_config, build_ocs_response, parse_search_payload
from .service import Searcher
from .text import build_key, normalize_options, normalize_qtype, normalize_text, qtype_label

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
# 单文件版由 build_single.py 把管理页整段注入到这里；包结构运行时为空，直接读 web/admin.html
ADMIN_HTML_FALLBACK = ""


async def read_payload(request: Request) -> dict:
    """兼容 JSON / 表单 / query，OCS 用哪种都能接。"""
    merged: dict = {key: value for key, value in request.query_params.items()}

    body = await request.body()
    if not body:
        return merged

    content_type = (request.headers.get("content-type") or "").lower()
    if "json" in content_type:
        try:
            data = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return merged
        if isinstance(data, dict):
            merged.update(data)
        return merged

    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        text = body.decode("latin-1", "ignore")

    parsed_form = parse_qs(text, keep_blank_values=True)
    for key, values in parsed_form.items():
        if not values:
            continue
        merged[key] = values[0] if len(values) == 1 else values

    # 有些请求会带 text/plain 但内容其实是 JSON
    if not parsed_form and text.strip().startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            merged.update(data)

    return merged


def _mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "****"
    return key[:3] + "****" + key[-4:]


def _ai_public_state(settings: Settings) -> dict:
    return {
        "enabled": settings.ai_enabled,
        "base_url": settings.ai_base_url,
        "model": settings.ai_model,
        "vision": settings.ai_vision,
        "api_key_set": bool(settings.ai_api_key),
        "api_key_masked": _mask_key(settings.ai_api_key),
        "chat_url": settings.chat_url,
        "timeout": settings.ai_timeout,
        "concurrency": settings.ai_concurrency,
        "thinking": settings.ai_thinking,
        "max_tokens": settings.ai_max_tokens,
        "env_file": str(ENV_PATH),
    }


def create_app(settings: Settings | None = None) -> FastAPI:
    config = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        database = Database(config.db_path)
        index = MatchIndex()
        ai_client = AIClient(config)
        app.state.db = database
        app.state.index = index
        app.state.ai = ai_client
        app.state.searcher = Searcher(config, database, index, ai_client)
        index.ensure(database)
        try:
            yield
        finally:
            await ai_client.close()
            database.close()

    app = FastAPI(title="OCS AI 题库", version=__version__, lifespan=lifespan)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    def require_token(request: Request) -> None:
        if not config.token:
            return
        supplied = request.headers.get("x-token") or ""
        if not supplied:
            authorization = request.headers.get("authorization") or ""
            if authorization.lower().startswith("bearer "):
                supplied = authorization[7:].strip()
        if not supplied:
            supplied = request.query_params.get("token") or ""
        if supplied != config.token:
            raise HTTPException(
                status_code=401,
                detail="访问令牌无效：请点击管理页右上角「令牌」填写，或在 URL 后加 ?token=...",
            )

    # ------------------------------------------------------------------ 基础

    @app.get("/health")
    def health(request: Request):
        return {
            "ok": True,
            "version": __version__,
            "bank_size": request.app.state.db.count(),
            "ai_enabled": config.ai_enabled,
            "model": config.ai_model,
            "vision": config.ai_vision,
            "token_required": bool(config.token),
        }

    @app.get("/")
    def root():
        return RedirectResponse(url="/admin")

    @app.get("/admin", response_class=HTMLResponse)
    def admin_page():
        page = WEB_DIR / "admin.html"
        if page.is_file():
            return FileResponse(str(page), media_type="text/html; charset=utf-8")
        if ADMIN_HTML_FALLBACK:
            return HTMLResponse(ADMIN_HTML_FALLBACK, media_type="text/html; charset=utf-8")
        return HTMLResponse("<h1>缺少 web/admin.html</h1>", status_code=500)

    # ------------------------------------------------------------------ OCS

    @app.api_route("/ocs/search", methods=["POST", "GET"], dependencies=[Depends(require_token)])
    async def ocs_search(request: Request):
        payload = await read_payload(request)
        query = parse_search_payload(payload)
        outcome = await request.app.state.searcher.search(query)
        return JSONResponse(build_ocs_response(outcome))

    @app.get("/ocs/config", dependencies=[Depends(require_token)])
    def ocs_config(request: Request, mode: str = "gm"):
        base = config.public_url or str(request.base_url).rstrip("/")
        request_type = "fetch" if (mode or "").lower() == "fetch" else "GM_xmlhttpRequest"
        return build_ocs_config(base, config.token, request_type)

    # ------------------------------------------------------------------ 搜题

    @app.api_route("/api/search", methods=["POST", "GET"], dependencies=[Depends(require_token)])
    async def api_search(request: Request):
        payload = await read_payload(request)
        outcome = await request.app.state.searcher.search(parse_search_payload(payload))
        return {
            "hit": outcome.hit,
            "question": outcome.question,
            "answer": outcome.answer,
            "source": outcome.source,
            "score": round(float(outcome.score or 0.0), 4),
            "confidence": round(float(outcome.confidence or 0.0), 4),
            "qtype": outcome.qtype,
            "qtype_label": outcome.qtype_label or qtype_label(outcome.qtype),
            "model": outcome.model,
            "msg": outcome.msg,
            "error": outcome.error,
            "ai_raw": outcome.ai_raw,
            "ai_reason": outcome.ai_reason,
            "saved_id": outcome.saved_id,
            "latency_ms": outcome.latency_ms,
            "candidates": outcome.candidates,
        }

    # ------------------------------------------------------------------ 统计

    @app.get("/api/stats", dependencies=[Depends(require_token)])
    def api_stats(request: Request):
        data = request.app.state.db.stats()
        data["ai"] = {
            "enabled": config.ai_enabled,
            "model": config.ai_model,
            "base_url": config.ai_base_url,
            "vision": config.ai_vision,
            "auto_save": config.auto_save_ai,
        }
        data["index_size"] = request.app.state.index.size
        data["match_threshold"] = config.match_threshold
        data["token_required"] = bool(config.token)
        data["version"] = __version__
        return data

    # ------------------------------------------------------------------ 题库

    @app.get("/api/questions", dependencies=[Depends(require_token)])
    def api_questions(request: Request, page: int = 1, page_size: int = 50, q: str = "",
                      qtype: str = "", source: str = "", sort: str = "updated_desc"):
        return request.app.state.db.list_questions(
            page=page,
            page_size=page_size,
            q=q,
            qtype=qtype,
            source=source,
            sort=sort,
        )

    @app.get("/api/questions/export", dependencies=[Depends(require_token)])
    def api_export(request: Request):
        return {"items": request.app.state.db.export_all()}

    @app.get("/api/questions/{question_id}", dependencies=[Depends(require_token)])
    def api_question_detail(question_id: int, request: Request):
        item = request.app.state.db.get_question(question_id)
        if item is None:
            raise HTTPException(status_code=404, detail="题目不存在")
        return item

    @app.put("/api/questions/{question_id}", dependencies=[Depends(require_token)])
    async def api_update_question(question_id: int, request: Request):
        payload = await read_payload(request)
        try:
            item = request.app.state.db.update_question(question_id, payload)
        except QuestionConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if item is None:
            raise HTTPException(status_code=404, detail="题目不存在")
        return item

    @app.post("/api/questions", dependencies=[Depends(require_token)])
    async def api_add_question(request: Request):
        payload = await read_payload(request)
        question = str(payload.get("question") or payload.get("title") or "").strip()
        answer = str(payload.get("answer") or "").strip()
        if not question or not answer:
            raise HTTPException(status_code=400, detail="question 与 answer 不能为空")

        options = payload.get("options") or ""
        if isinstance(options, (list, tuple)):
            options = "\n".join(str(item) for item in options)
        options_text = str(options).strip()

        raw_type_value = payload.get("type") or payload.get("qtype")
        qtype = normalize_qtype(raw_type_value)
        raw_qtype = str(payload.get("raw_qtype") or "").strip()
        if not raw_qtype and raw_type_value is not None:
            raw_qtype = str(raw_type_value).strip()
        images_value = payload.get("images")
        images_list = parse_images(images_value)
        key = build_key(question, options_text, images_list)
        if not key:
            raise HTTPException(status_code=400, detail="题目归一化后为空，无法入库")

        source = str(payload.get("source") or "manual").strip().lower()
        if source not in {"ai", "import", "manual"}:
            source = "manual"

        database = request.app.state.db
        question_id, created = database.upsert(
            question=question,
            norm=key,
            title_norm=normalize_text(question),
            options_norm=normalize_options(options_text),
            answer=answer,
            qtype=qtype,
            options=options_text,
            source=source,
            confidence=1.0,
            reason=str(payload.get("reason") or ""),
            raw_output=str(payload.get("raw_output") or ""),
            raw_qtype=raw_qtype,
            images=images_list,
            note=str(payload.get("note") or ""),
        )
        return {
            "id": question_id,
            "created": created,
            "qtype": qtype,
            "qtype_label": qtype_label(qtype),
        }

    @app.post("/api/questions/import", dependencies=[Depends(require_token)])
    async def api_import_questions(request: Request):
        raw = (await request.body()).decode("utf-8", "ignore")
        text = raw
        data = None
        if raw.strip():
            try:
                data = json.loads(raw)
            except ValueError:
                data = None
        if isinstance(data, dict):
            if isinstance(data.get("items"), list):
                text = json.dumps(data["items"], ensure_ascii=False)
            elif isinstance(data.get("text"), str):
                text = data["text"]
        return import_into(request.app.state.db, text)

    @app.delete("/api/questions/{question_id}", dependencies=[Depends(require_token)])
    def api_delete_question(question_id: int, request: Request):
        if not request.app.state.db.delete(question_id):
            raise HTTPException(status_code=404, detail="题目不存在")
        return {"deleted": True}

    @app.post("/api/questions/purge-ai", dependencies=[Depends(require_token)])
    def api_purge_ai(request: Request):
        return {"deleted": request.app.state.db.delete_ai()}

    # ------------------------------------------------------------------ 日志 / AI

    @app.get("/api/logs", dependencies=[Depends(require_token)])
    def api_logs(request: Request, limit: int = 50):
        return {"items": request.app.state.db.recent_logs(limit)}

    @app.post("/api/logs/clear", dependencies=[Depends(require_token)])
    def api_clear_logs(request: Request):
        return {"deleted": request.app.state.db.clear_logs()}

    @app.post("/api/ai/ping", dependencies=[Depends(require_token)])
    async def api_ai_ping(request: Request):
        if not config.ai_enabled:
            return {"ok": False, "error": "未启用 AI：请在「AI 设置」里填写 Key，或编辑 .env 后重启服务"}
        try:
            result = await request.app.state.ai.ask(title="中国的首都是哪里？", qtype="completion")
        except AIError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "answer": result.raw_answer, "model": result.model, "latency_ms": result.latency_ms}

    # ------------------------------------------------------------------ AI 设置

    @app.get("/api/settings/ai", dependencies=[Depends(require_token)])
    def api_get_ai_settings():
        return _ai_public_state(config)

    @app.post("/api/settings/ai", dependencies=[Depends(require_token)])
    async def api_save_ai_settings(request: Request):
        payload = await read_payload(request)

        base_url = str(payload.get("base_url") or config.ai_base_url or "").strip().rstrip("/")
        if not base_url.startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="接口地址必须以 http:// 或 https:// 开头")

        model = str(payload.get("model") or config.ai_model or "").strip()
        if not model:
            raise HTTPException(status_code=400, detail="模型名不能为空")

        thinking = str(payload.get("thinking") or config.ai_thinking or "auto").strip().lower()
        if thinking not in {"auto", "off", "low", "medium", "high"}:
            thinking = "auto"

        try:
            max_tokens = int(payload.get("max_tokens") or config.ai_max_tokens)
        except (TypeError, ValueError):
            max_tokens = config.ai_max_tokens
        max_tokens = max(64, min(8192, max_tokens))

        api_key = str(payload.get("api_key") or "").strip()
        if api_key.lower().startswith("bearer "):
            api_key = api_key[7:].strip()
        vision = payload.get("vision")
        if isinstance(vision, str):
            vision = vision.strip().lower() in {"1", "true", "yes", "on"}

        updates: dict[str, str] = {
            "AI_BASE_URL": base_url,
            "AI_MODEL": model,
            "AI_THINKING": thinking,
            "AI_MAX_TOKENS": str(max_tokens),
        }
        if api_key:
            updates["AI_API_KEY"] = api_key
        if isinstance(vision, bool):
            updates["AI_VISION"] = "true" if vision else "false"

        try:
            save_env(updates)
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"写入 .env 失败：{exc}") from exc

        for key, value in updates.items():
            os.environ[key] = value

        config.ai_base_url = base_url
        config.ai_model = model
        config.ai_thinking = thinking
        config.ai_max_tokens = max_tokens
        if api_key:
            config.ai_api_key = api_key
        if isinstance(vision, bool):
            config.ai_vision = vision
        config.ai_enabled = resolve_ai_enabled(config.ai_base_url, config.ai_api_key)

        await request.app.state.ai.reset()
        return {"ok": True, "saved_to": str(ENV_PATH), **_ai_public_state(config)}

    @app.post("/api/settings/reload", dependencies=[Depends(require_token)])
    async def api_reload_ai_settings(request: Request):
        reload_ai_settings(config)
        await request.app.state.ai.reset()
        return {"ok": True, "reloaded_from": str(ENV_PATH), **_ai_public_state(config)}

    return app


app = create_app()
