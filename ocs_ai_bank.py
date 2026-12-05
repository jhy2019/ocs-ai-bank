#!/usr/bin/env python3
"""OCS AI 题库 · 单文件版

本地题库优先、AI 兜底、答案自动入库，接口按 OCS 的 AnswererWrapper 规范实现。

    python ocs_ai_bank.py                # 默认 http://127.0.0.1:8000/admin
    python ocs_ai_bank.py --port 9000    # 换端口
    python ocs_ai_bank.py --no-browser   # 不自动打开浏览器

首次运行会自动 pip 安装 fastapi / uvicorn / httpx。
配置可写在同目录 .env，也可以直接在管理页「AI 设置」里填（会写回 .env）。

本文件由 build_single.py 从 app/ 与 web/admin.html 生成，请勿手改。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import parse_qs, urlencode

BASE = Path(__file__).resolve().parent
ENV_PATH = BASE / ".env"
__version__ = "2.0.0"


def _ensure_dependencies() -> None:
    """首次运行时自动安装缺失的第三方依赖。"""
    required = [
        ("fastapi", "fastapi>=0.110,<1.0"),
        ("uvicorn", "uvicorn[standard]>=0.29"),
        ("httpx", "httpx>=0.27"),
    ]
    missing = [spec for module, spec in required if importlib.util.find_spec(module) is None]
    if not missing:
        return
    print("首次运行，正在安装依赖：" + "  ".join(missing))
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", *missing])
    except (OSError, subprocess.CalledProcessError) as exc:
        print("依赖安装失败：", exc)
        print("请手动执行：", sys.executable, "-m", "pip", "install", *missing)
        raise SystemExit(1)


_ensure_dependencies()

import httpx
import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse


# --------------------------------------------------------------------------
# app/config.py
# --------------------------------------------------------------------------

ROOT = BASE
# 默认读脚本同目录 .env；Linux / Docker 部署可用 OCS_BANK_ENV 指到可写目录
ENV_PATH = Path(os.environ.get("OCS_BANK_ENV") or ROOT / ".env").expanduser()


def _load_dotenv(path: Path) -> None:
    """极简 .env 读取：KEY=VALUE，# 开头为注释，不覆盖已有环境变量。"""
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.lower().startswith("export "):
            line = line[7:].strip()
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _text(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _int(name: str, default: int) -> int:
    try:
        return int(float((os.environ.get(name) or "").strip()))
    except (TypeError, ValueError):
        return default


def _float(name: str, default: float) -> float:
    try:
        return float((os.environ.get(name) or "").strip())
    except (TypeError, ValueError):
        return default


def _bool(name: str, default: bool) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "y", "on", "是"}


# ---------------------------------------------------------------------------
# .env 读写（管理页保存 AI 配置用）
# ---------------------------------------------------------------------------

_NEED_QUOTE = {" ", "#", '"', "'", "\t"}

_AI_ENV_KEYS = (
    "AI_BASE_URL",
    "AI_API_KEY",
    "AI_MODEL",
    "AI_ENABLED",
    "AI_VISION",
    "AI_TIMEOUT",
    "AI_MAX_TOKENS",
    "AI_TEMPERATURE",
    "AI_CONCURRENCY",
    "AI_RETRIES",
    "AI_JSON_MODE",
    "AI_THINKING",
    "AI_EXTRA_BODY",
)

_AI_FIELDS = (
    "ai_base_url",
    "ai_api_key",
    "ai_model",
    "ai_enabled",
    "ai_vision",
    "ai_timeout",
    "ai_max_tokens",
    "ai_temperature",
    "ai_concurrency",
    "ai_retries",
    "ai_json_mode",
    "ai_thinking",
    "ai_extra_body",
)

_THINKING_MODES = ("auto", "off", "low", "medium", "high")


def _thinking_mode(value: str, default: str = "auto") -> str:
    text = (value or "").strip().lower()
    return text if text in _THINKING_MODES else default


def read_env_file(path: Path | None = None) -> dict[str, str]:
    """按 .env 语法读取键值对：忽略注释和空行，去掉成对引号。"""
    target = Path(path) if path else ENV_PATH
    values: dict[str, str] = {}
    if not target.is_file():
        return values
    try:
        lines = target.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return values

    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.lower().startswith("export "):
            line = line[7:].strip()
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def _format_env_value(value: str) -> str:
    text = str(value).replace("\r", " ").replace("\n", " ").strip()
    if not text:
        return ""
    if any(ch in _NEED_QUOTE for ch in text):
        if '"' not in text:
            return '"' + text + '"'
        if "'" not in text:
            return "'" + text + "'"
    return text


def save_env(updates: dict[str, str], path: Path | None = None) -> Path:
    """把键值写回 .env：已有行原位替换，新键追加，其余注释原样保留。"""
    target = Path(path) if path else ENV_PATH
    lines: list[str] = []
    if target.is_file():
        try:
            lines = target.read_text(encoding="utf-8-sig").splitlines()
        except OSError:
            lines = []

    pending = {key: str(value) for key, value in updates.items()}
    output: list[str] = []

    for raw in lines:
        stripped = raw.strip()
        key = ""
        if stripped and not stripped.startswith("#") and "=" in stripped:
            head = stripped[7:].strip() if stripped.lower().startswith("export ") else stripped
            key = head.partition("=")[0].strip()
        if key and key in pending:
            output.append(key + "=" + _format_env_value(pending.pop(key)))
        else:
            output.append(raw)

    if pending:
        if output and output[-1].strip():
            output.append("")
        output.append("# ---- 由管理页写入 ----")
        for key, value in pending.items():
            output.append(key + "=" + _format_env_value(value))

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(output).rstrip("\n") + "\n", encoding="utf-8")
    return target


def resolve_ai_enabled(base_url: str, api_key: str) -> bool:
    """auto 规则：有 Key 就启用；本地地址（Ollama 等）没有 Key 也启用。"""
    host = (base_url or "").split("//")[-1].split("/")[0].split(":")[0].lower()
    return bool(api_key) or host in {"127.0.0.1", "localhost", "0.0.0.0"}


def reload_ai_settings(settings) -> "Settings":
    """重新读取 .env 里的 AI 配置，原地更新正在运行的 Settings。"""
    values = read_env_file()
    for key in _AI_ENV_KEYS:
        if key in values:
            os.environ[key] = values[key]

    fresh = load_settings()
    for name in _AI_FIELDS:
        setattr(settings, name, getattr(fresh, name))
    return settings


@dataclass
class Settings:
    # 服务
    host: str = "127.0.0.1"
    port: int = 8000
    public_url: str = ""
    token: str = ""

    # 题库
    db_path: Path = ROOT / "data" / "bank.db"
    match_threshold: float = 0.87
    candidate_threshold: float = 0.55
    max_candidates: int = 3
    auto_save_ai: bool = True

    # AI
    ai_base_url: str = "https://api.deepseek.com"
    ai_api_key: str = ""
    ai_model: str = "deepseek-chat"
    ai_enabled: bool = False
    ai_vision: bool = False
    ai_timeout: float = 30.0
    ai_max_tokens: int = 1024
    ai_temperature: float = 0.0
    ai_concurrency: int = 4
    ai_retries: int = 1
    ai_json_mode: bool = False
    # auto / off / low / medium / high：控制推理（思考）开销
    ai_thinking: str = "auto"
    # 原样合并进请求体的 JSON 字符串，用来适配各家的特殊参数
    ai_extra_body: str = ""

    @property
    def chat_url(self) -> str:
        base = self.ai_base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return base + "/chat/completions"


def load_settings() -> Settings:
    _load_dotenv(ENV_PATH)

    settings = Settings()
    settings.host = _text("HOST", settings.host) or settings.host
    settings.port = _int("PORT", settings.port)
    settings.public_url = _text("PUBLIC_URL")
    settings.token = _text("TOKEN")

    db_path = _text("DB_PATH")
    if db_path:
        path = Path(db_path)
        settings.db_path = path if path.is_absolute() else ROOT / path

    settings.ai_base_url = _text("AI_BASE_URL", settings.ai_base_url) or settings.ai_base_url
    settings.ai_api_key = _text("AI_API_KEY")
    settings.ai_model = _text("AI_MODEL", settings.ai_model) or settings.ai_model
    settings.ai_vision = _bool("AI_VISION", False)
    settings.ai_timeout = max(3.0, _float("AI_TIMEOUT", settings.ai_timeout))
    settings.ai_max_tokens = max(64, _int("AI_MAX_TOKENS", settings.ai_max_tokens))
    settings.ai_temperature = min(2.0, max(0.0, _float("AI_TEMPERATURE", settings.ai_temperature)))
    settings.ai_concurrency = max(1, _int("AI_CONCURRENCY", settings.ai_concurrency))
    settings.ai_retries = max(0, min(5, _int("AI_RETRIES", settings.ai_retries)))
    settings.ai_json_mode = _bool("AI_JSON_MODE", False)
    settings.ai_thinking = _thinking_mode(_text("AI_THINKING"), settings.ai_thinking)
    settings.ai_extra_body = _text("AI_EXTRA_BODY")

    settings.match_threshold = min(0.999, max(0.5, _float("MATCH_THRESHOLD", settings.match_threshold)))
    settings.candidate_threshold = max(
        0.3, min(settings.match_threshold, _float("CANDIDATE_THRESHOLD", settings.candidate_threshold))
    )
    settings.max_candidates = max(1, min(5, _int("MAX_CANDIDATES", settings.max_candidates)))
    settings.auto_save_ai = _bool("AUTO_SAVE_AI", True)

    raw_enabled = _text("AI_ENABLED").lower()
    if raw_enabled in {"1", "true", "yes", "y", "on"}:
        settings.ai_enabled = True
    elif raw_enabled in {"0", "false", "no", "n", "off"}:
        settings.ai_enabled = False
    else:
        # auto：有 Key 就启用；本地 Ollama 之类的地址没有 Key 也启用
        settings.ai_enabled = resolve_ai_enabled(settings.ai_base_url, settings.ai_api_key)

    return settings


# --------------------------------------------------------------------------
# app/text.py
# --------------------------------------------------------------------------

__all__ = [
    "bigrams",
    "build_key",
    "extract_data_urls",
    "image_digest",
    "infer_qtype",
    "normalize_options",
    "normalize_qtype",
    "normalize_text",
    "sanitize_answer",
    "similarity",
    "split_options",
    "to_halfwidth",
]

# ---------------------------------------------------------------------------
# 正则
# ---------------------------------------------------------------------------

_TYPE_WORDS = r"单项?选择|多项?选择|不定项选择|判断|填空|简答|论述|材料分析|名词解释|计算"

_HTML_RE = re.compile(r"<[^>]{0,300}>")
_DATA_URL_RE = re.compile(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]{40,}")
_IMAGE_TAG_RE = re.compile(r"[\[【(（]\s*图片\s*\d*\s*[\]】)）]")
_TYPE_BRACKET_RE = re.compile(r"[\[【(（]\s*(?:" + _TYPE_WORDS + r")\s*题?\s*[\]】)）]")
_TYPE_HEAD_RE = re.compile(r"^\s*(?:" + _TYPE_WORDS + r")\s*题?\s*[:：]?\s*")
_SCORE_RE = re.compile(r"[（(]\s*\d+(?:\.\d+)?\s*分\s*[）)]")
_LEADING_NO_RE = re.compile(r"^\s*(?:第\s*)?[0-9]{1,4}\s*[、.．)）]\s*")
_OPTION_PREFIX_RE = re.compile(r"^\s*[A-Ha-h]\s*[.、．)）:：]\s*")
_NON_WORD_RE = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")

_PLACEHOLDER_EMPTY = {"", "undefined", "null", "none", "${title}", "${options}", "${type}", "${images}"}

_QUOTES = "\"'“”‘’"
_TAILS = "。；;，,.、"
_PREFIXES = ("正确答案", "答案", "answer", "correct answer")

_JUDGE_TRUE = {"对", "正确", "是", "√", "t", "true", "yes", "y", "1"}
_JUDGE_FALSE = {"错", "错误", "否", "×", "x", "f", "false", "no", "n", "0"}

_QTYPE_MAP = {
    "single": "single",
    "radio": "single",
    "单选": "single",
    "单选题": "single",
    "单项选择": "single",
    "multiple": "multiple",
    "checkbox": "multiple",
    "multi": "multiple",
    "多选": "multiple",
    "多选题": "multiple",
    "多项选择": "multiple",
    "judgement": "judgement",
    "judge": "judgement",
    "tf": "judgement",
    "truefalse": "judgement",
    "判断": "judgement",
    "判断题": "judgement",
    "completion": "completion",
    "fill": "completion",
    "blank": "completion",
    "填空": "completion",
    "填空题": "completion",
    "essay": "essay",
    "shortanswer": "essay",
    "简答": "essay",
    "问答题": "essay",
}

_QTYPE_NUMBER = {1: "single", 2: "multiple", 3: "judgement", 4: "completion"}


# ---------------------------------------------------------------------------
# 基础归一化
# ---------------------------------------------------------------------------


def to_halfwidth(text: str) -> str:
    """全角转半角（含全角空格）。"""
    out = []
    for ch in text:
        code = ord(ch)
        if code == 0x3000:
            out.append(" ")
        elif 0xFF01 <= code <= 0xFF5E:
            out.append(chr(code - 0xFEE0))
        else:
            out.append(ch)
    return "".join(out)


def strip_noise(text: str) -> str:
    """去掉 HTML、base64、[图片1]、【单选题】、题号、分值等噪声，保留原意。"""
    s = to_halfwidth(text or "")
    s = _DATA_URL_RE.sub(" ", s)
    s = _HTML_RE.sub(" ", s)
    s = _IMAGE_TAG_RE.sub(" ", s)
    s = _TYPE_BRACKET_RE.sub(" ", s)
    s = _TYPE_HEAD_RE.sub("", s)
    s = _SCORE_RE.sub(" ", s)
    s = _LEADING_NO_RE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def normalize_text(text: str) -> str:
    """匹配用文本：小写 + 仅保留中英文数字。"""
    return _NON_WORD_RE.sub("", strip_noise(text).lower())


def split_options(options) -> list[str]:
    """把选项统一拆成列表，并去掉“A.”“B、”之类的前缀。"""
    if options is None:
        return []

    items: list[str]
    if isinstance(options, (list, tuple)):
        items = [str(item) for item in options]
    else:
        text = str(options).strip()
        if not text:
            return []
        parsed = None
        if text.startswith("[") and text.endswith("]"):
            try:
                parsed = json.loads(text)
            except (ValueError, TypeError):
                parsed = None
        if isinstance(parsed, list):
            items = [str(item) for item in parsed]
        else:
            items = re.split(r"[\r\n]+", text)

    result: list[str] = []
    for item in items:
        line = _OPTION_PREFIX_RE.sub("", str(item).strip()).strip()
        if line:
            result.append(line)
    return result


def normalize_options(options) -> str:
    """选项签名：所有选项归一化后拼接，用于区分“题干相同、选项不同”的题。"""
    return "".join(normalize_text(item) for item in split_options(options))


def bigrams(text: str) -> frozenset[str]:
    if not text:
        return frozenset()
    if len(text) < 2:
        return frozenset({text})
    return frozenset(text[i : i + 2] for i in range(len(text) - 1))


def similarity(a: str, b: str) -> float:
    """0~1 相似度：bigram Dice 为主，编辑距离为辅；包含关系给保底分。"""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0

    short, long = (a, b) if len(a) <= len(b) else (b, a)
    ratio = SequenceMatcher(None, a, b, autojunk=False).ratio()
    ga, gb = bigrams(a), bigrams(b)
    total = len(ga) + len(gb)
    dice = (2.0 * len(ga & gb) / total) if total else 0.0
    score = 0.45 * ratio + 0.55 * dice

    if len(short) >= 6 and short in long:
        score = max(score, 0.78 + 0.2 * (len(short) / len(long)))

    return min(1.0, score)


# ---------------------------------------------------------------------------
# 题库键
# ---------------------------------------------------------------------------


def image_digest(images) -> str:
    if not images:
        return ""
    digest = hashlib.sha1()
    for item in images:
        digest.update(str(item).encode("utf-8", "ignore"))
    return digest.hexdigest()[:12]


def extract_data_urls(text: str) -> tuple[str, list[str]]:
    """从题干里拆出内联 base64 图片，返回 (去掉图片的题干, 图片列表)。"""
    body = text or ""
    urls = _DATA_URL_RE.findall(body)
    if urls:
        body = _DATA_URL_RE.sub(" ", body)
    return body, urls


def build_key(title: str, options="", images=None) -> str:
    """题库唯一键：题干 + 选项签名（+ 图片指纹）。"""
    parts = [normalize_text(title)]
    option_sig = normalize_options(options)
    if option_sig:
        parts.append(option_sig)
    key = "#".join(part for part in parts if part)
    fingerprint = image_digest(images)
    if fingerprint:
        key = key + "@" + fingerprint
    return key


def is_empty_value(value) -> bool:
    """OCS 没有传某个占位符时可能原样留下 ${options}，这里统一视为空。"""
    text = str(value if value is not None else "").strip()
    return text.lower() in _PLACEHOLDER_EMPTY


# ---------------------------------------------------------------------------
# 题型
# ---------------------------------------------------------------------------


def normalize_qtype(value) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return _QTYPE_NUMBER.get(value, "")
    text = str(value).strip().lower()
    if not text:
        return ""
    if text.isdigit():
        return _QTYPE_NUMBER.get(int(text), "")
    if text in _QTYPE_MAP:
        return _QTYPE_MAP[text]
    for key, mapped in _QTYPE_MAP.items():
        if len(key) >= 2 and key in text:
            return mapped
    return ""


def infer_qtype(qtype, options=None) -> str:
    """题型未知时按选项猜：两选项且为对/错 → 判断；有选项 → 单选；没选项 → 填空。"""
    normalized = normalize_qtype(qtype)
    if normalized:
        return normalized

    opts = split_options(options)
    if not opts:
        return "completion"
    words = {normalize_text(item) for item in opts}
    if len(opts) == 2 and words <= _JUDGE_TRUE | _JUDGE_FALSE:
        return "judgement"
    return "single"


# ---------------------------------------------------------------------------
# 答案
# ---------------------------------------------------------------------------


def _clean_answer(raw: str) -> str:
    s = to_halfwidth(str(raw or "").strip())

    if s.startswith("```"):
        s = s[3:]
        end = s.rfind("```")
        if end != -1:
            s = s[:end]
        s = s.strip()
        first_line, sep, rest = s.partition("\n")
        if sep and re.fullmatch(r"[A-Za-z0-9_+-]*", first_line.strip()):
            s = rest.strip()

    s = s.strip().strip(_QUOTES).strip()

    lowered = s.lower()
    for prefix in _PREFIXES:
        if lowered.startswith(prefix):
            s = s[len(prefix) :].lstrip(" \t:：是为")
            break

    s = s.rstrip(_TAILS).strip()
    return s


def _letter_answer(text: str, option_count: int = 0) -> str:
    """只保留选项字母，例如 "A, C" → "AC"。"""
    s = re.sub(r"[\s,，、;；/&和及#]+", "", str(text or "")).upper()
    if not re.fullmatch(r"[A-H]{1,8}", s):
        return ""
    s = "".join(sorted(set(s)))
    if option_count and (ord(s[-1]) - 64) > option_count:
        return ""
    return s


def _judgement(text: str) -> str:
    compact = normalize_text(text)
    if not compact:
        return ""
    if compact in _JUDGE_TRUE:
        return "对"
    if compact in _JUDGE_FALSE:
        return "错"
    if compact.startswith(("正确", "对", "√")):
        return "对"
    if compact.startswith(("错误", "错", "×")):
        return "错"
    return ""


def _judgement_option(mapped: str, options: list[str]) -> str:
    """判断题优先回填选项原文（“正确/错误”或“对/错”），让 OCS 的文本匹配直接命中。"""
    words = _JUDGE_TRUE if mapped == "对" else _JUDGE_FALSE
    for option in options:
        if normalize_text(option) in words:
            return option
    return ""


def match_option_text(text: str, options) -> str:
    """把「选项原文」映射回字母，例如 "北京" → "A"。"""
    opts = split_options(options)
    if not opts:
        return ""
    target = normalize_text(text)
    if not target:
        return ""

    best_index, best_score = -1, 0.0
    for index, option in enumerate(opts):
        candidate = normalize_text(option)
        if not candidate:
            continue
        if candidate == target:
            return chr(65 + index)
        score = similarity(target, candidate)
        if score > best_score:
            best_score, best_index = score, index

    if best_index >= 0 and best_score >= 0.8:
        return chr(65 + best_index)
    return ""


def sanitize_answer(raw, qtype: str = "", options=None) -> str:
    """把 AI / 题库的答案整理成 OCS 能识别的格式。

    - 单选：字母 "A"
    - 多选：字母连写 "AC"
    - 判断："对" / "错"
    - 填空：原文，多空用 "|" 分隔
    """
    text = _clean_answer(str(raw or ""))
    if not text:
        return ""

    opts = split_options(options)
    qt = normalize_qtype(qtype)
    compact = normalize_text(text)

    if qt == "judgement":
        mapped = _judgement(compact)
        if mapped:
            return _judgement_option(mapped, opts) or mapped
        return text

    if qt in {"single", "multiple"}:
        letters = _letter_answer(text, len(opts))
        if letters:
            if qt == "single":
                return letters[0]
            # OCS 默认用 # 拆分多选答案，必须返回 "A#C" 而不是 "AC"
            return "#".join(letters)
        if qt == "single":
            prefix = re.match(r"^\s*\(?([A-Ha-h])\)?\s*[.、．)）:：]", text)
            if prefix:
                return prefix.group(1).upper()
        mapped = match_option_text(text, opts)
        return mapped or text

    if opts:
        letters = _letter_answer(text, len(opts))
        if letters:
            return letters[0] if len(letters) == 1 else "#".join(letters)
        mapped = match_option_text(text, opts)
        if mapped:
            return mapped

    return text


# --------------------------------------------------------------------------
# app/db.py
# --------------------------------------------------------------------------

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


# --------------------------------------------------------------------------
# app/matcher.py
# --------------------------------------------------------------------------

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


# --------------------------------------------------------------------------
# app/ai.py
# --------------------------------------------------------------------------

SYSTEM_PROMPT = (
    "你是一名严谨的答题助手。我会给你一道题的题型、题干和选项，请直接给出标准答案。\n"
    '只输出一个 JSON 对象，格式为 {"answer":"答案","confidence":0.9}；不要输出解释、不要输出 Markdown、不要加代码块。\n'
    "输出规则：\n"
    '1. 单选题（type=single）：answer 只写正确选项的字母，例如 "A"。\n'
    '2. 多选题（type=multiple）：answer 写全部正确选项的字母，按字母顺序连写，例如 "AC"，不要加逗号、空格。\n'
    '3. 判断题（type=judgement）：answer 只写 "对" 或 "错"。\n'
    '4. 填空题（type=completion）：answer 按空格顺序写答案，多个空用竖线 | 分隔，例如 "北京|上海"；不要写序号、引号或解释。\n'
    "5. 其他题型：选择题按选项字母作答，文字题直接给出答案文本。\n"
    "6. 题干或选项中出现 [图片1] 这类标记时，表示对应图片已随消息附上，请结合图片内容作答。\n"
    "7. 即使不确定也要给出最可能的答案，answer 不能为空。\n"
    "8. confidence 是你对该答案的把握，0 到 1 之间的小数。"
)

_TYPE_LABELS = {
    "single": "单选 single",
    "multiple": "多选 multiple",
    "judgement": "判断 judgement",
    "completion": "填空 completion",
    "essay": "简答 essay",
}


def _thinking_params(mode: str, base_url: str) -> dict:
    """把思考模式翻译成对应厂商的参数；该厂商不支持时返回空字典。"""
    mode = (mode or "").strip().lower()
    if mode not in {"off", "low", "medium", "high"}:
        return {}

    host = (base_url or "").lower()

    # deepseek-chat 本身不思考；deepseek-reasoner 没有关闭思考的开关
    if "deepseek" in host:
        return {}

    if "dashscope" in host or "aliyuncs.com" in host:
        if mode == "off":
            return {"enable_thinking": False}
        budgets = {"low": 1024, "medium": 4096, "high": 8192}
        return {"enable_thinking": True, "thinking_budget": budgets[mode]}

    if "openrouter.ai" in host:
        if mode == "off":
            return {"reasoning": {"enabled": False}}
        return {"reasoning": {"effort": mode}}

    if mode == "off":
        return {"reasoning_effort": "minimal"}
    return {"reasoning_effort": mode}


def _parse_extra_body(raw: str) -> dict:
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


class AIError(RuntimeError):
    def __init__(self, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass
class AIResult:
    raw_answer: str
    confidence: float
    reason: str
    raw_text: str
    model: str
    latency_ms: int


class AIClient:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client: httpx.AsyncClient | None = None
        self._sem = asyncio.Semaphore(max(1, settings.ai_concurrency))
        # 某家接口不认思考参数时置 True，之后不再发送，避免每次多一次 400
        self._thinking_disabled = False

    # ------------------------------------------------------------------ 生命周期

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            headers = {"Content-Type": "application/json"}
            if self._settings.ai_api_key:
                headers["Authorization"] = f"Bearer {self._settings.ai_api_key}"
            timeout = httpx.Timeout(self._settings.ai_timeout, connect=min(10.0, self._settings.ai_timeout))
            self._client = httpx.AsyncClient(
                timeout=timeout,
                headers=headers,
                limits=httpx.Limits(
                    max_connections=max(4, self._settings.ai_concurrency * 2),
                    max_keepalive_connections=4,
                ),
            )
        return self._client

    async def close(self) -> None:
        client = self._client
        self._client = None
        if client is not None and not client.is_closed:
            await client.aclose()

    async def reset(self) -> None:
        """配置变更后调用：下次请求会用新的地址 / Key / 并发重建连接。"""
        await self.close()
        self._sem = asyncio.Semaphore(max(1, self._settings.ai_concurrency))
        self._thinking_disabled = False

    # ------------------------------------------------------------------ 调用

    async def ask(self, *, title: str, options_text: str = "", qtype: str = "",
                  images: list[str] | None = None) -> AIResult:
        if not self._settings.ai_enabled:
            raise AIError("未启用 AI：请在 .env 里配置 AI_API_KEY，或把 AI_BASE_URL 指向本地模型")

        attempts = max(1, self._settings.ai_retries + 1)
        last_error = "AI 请求失败"

        async with self._sem:
            for attempt in range(attempts):
                try:
                    return await self._request(
                        title=title, options_text=options_text, qtype=qtype, images=images
                    )
                except AIError as exc:
                    last_error = str(exc)
                    if not exc.retryable or attempt + 1 >= attempts:
                        break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # 兜底：不把 SDK 异常泄漏到接口层
                    last_error = f"AI 请求异常：{exc}"
                    break
                await asyncio.sleep(0.6 * (attempt + 1))

        raise AIError(last_error)

    async def _request(self, *, title: str, options_text: str, qtype: str,
                       images: list[str] | None) -> AIResult:
        client = await self._http()
        payload = self._payload(title, options_text, qtype, images, with_thinking=True)

        started = time.perf_counter()
        response = await self._post(client, payload)

        # 接口不认识思考参数时返回 400：去掉这些参数重试一次，并记住不再发送
        if response.status_code == 400 and self._thinking_active():
            self._thinking_disabled = True
            payload = self._payload(title, options_text, qtype, images, with_thinking=False)
            response = await self._post(client, payload)

        latency = int((time.perf_counter() - started) * 1000)

        if response.status_code >= 400:
            raise AIError(
                _http_error_hint(response.status_code, response.text),
                retryable=_retryable_status(response.status_code),
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise AIError("AI 接口返回的不是 JSON，请检查 AI_BASE_URL 是否指向 OpenAI 兼容接口") from exc

        text = _extract_content(data)
        if not text:
            raise AIError("AI 返回内容为空，请检查模型名、API Key 与接口地址")

        answer, confidence, reason = _parse_payload(text)
        return AIResult(
            raw_answer=answer,
            confidence=confidence,
            reason=reason,
            raw_text=text,
            model=str(data.get("model") or self._settings.ai_model),
            latency_ms=latency,
        )

    async def _post(self, client: httpx.AsyncClient, payload: dict) -> httpx.Response:
        try:
            return await client.post(self._settings.chat_url, json=payload)
        except httpx.TimeoutException as exc:
            raise AIError(f"AI 请求超时（{self._settings.ai_timeout:g} 秒）", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise AIError(f"AI 请求失败：{exc}", retryable=True) from exc

    def _thinking_active(self) -> bool:
        if self._thinking_disabled or self._settings.ai_thinking == "auto":
            return False
        return bool(_thinking_params(self._settings.ai_thinking, self._settings.ai_base_url))

    # ------------------------------------------------------------------ 请求体

    def _payload(self, title: str, options_text: str, qtype: str,
                 images: list[str] | None, with_thinking: bool = True) -> dict:
        content = f"题型：{_TYPE_LABELS.get(qtype, qtype or '未知')}\n题目：{title}"
        if (options_text or "").strip():
            content += "\n选项：\n" + options_text.strip()

        picture_urls = [str(item) for item in (images or []) if str(item).strip()][:6]
        user_content: object = content

        if picture_urls and self._settings.ai_vision:
            parts: list[dict] = [{"type": "text", "text": content}]
            for url in picture_urls:
                parts.append({"type": "image_url", "image_url": {"url": url}})
            user_content = parts
        elif picture_urls:
            content += "\n（本题含图片，当前模型未启用图片解析，请尽量按文字作答）"
            user_content = content

        payload = {
            "model": self._settings.ai_model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
            "stream": False,
            "temperature": self._settings.ai_temperature,
            "max_tokens": self._settings.ai_max_tokens,
        }
        if self._settings.ai_json_mode:
            payload["response_format"] = {"type": "json_object"}

        # 思考（推理）开销控制：按厂商能力注入不同字段
        if with_thinking and self._thinking_active():
            payload.update(_thinking_params(self._settings.ai_thinking, self._settings.ai_base_url))

        # 自定义参数优先级最高，方便适配各种中转 / 私有部署
        payload.update(_parse_extra_body(self._settings.ai_extra_body))
        return payload


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------


def _extract_content(data) -> str:
    try:
        choice = data["choices"][0]
    except (KeyError, IndexError, TypeError):
        return ""

    message = choice.get("message") if isinstance(choice, dict) else None
    content = message.get("content") if isinstance(message, dict) else None

    if isinstance(content, list):
        pieces = []
        for part in content:
            if isinstance(part, dict):
                pieces.append(str(part.get("text") or ""))
            else:
                pieces.append(str(part))
        return "".join(pieces).strip()

    if content is not None:
        return str(content).strip()

    if isinstance(choice, dict) and choice.get("text") is not None:
        return str(choice["text"]).strip()

    return ""


def _strip_fence(text: str) -> str:
    s = (text or "").strip()
    if not s.startswith("```"):
        return s
    s = s[3:]
    end = s.rfind("```")
    if end != -1:
        s = s[:end]
    s = s.strip()
    first_line, sep, rest = s.partition("\n")
    if sep and re.fullmatch(r"[A-Za-z0-9_+-]*", first_line.strip()):
        s = rest.strip()
    return s


def _json_object(text: str):
    if not text:
        return None
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except (ValueError, TypeError):
            return None
    return None


def _as_float(value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if 1.0 < number <= 100.0:
        number = number / 100.0
    return number


def _parse_payload(text: str) -> tuple[str, float, str]:
    body = _strip_fence(text)
    obj = _json_object(body)

    answer = ""
    confidence = 0.0
    reason = ""

    if isinstance(obj, dict):
        value = None
        for key in ("answer", "answers", "result", "答案", "correct", "value", "content"):
            if key in obj and obj[key] is not None:
                value = obj[key]
                break
        if isinstance(value, (list, tuple)):
            answer = "|".join(str(item) for item in value)
        elif value is not None:
            answer = str(value)
        confidence = _as_float(obj.get("confidence", obj.get("score")))
        reason = str(obj.get("reason") or obj.get("explanation") or obj.get("解析") or "")

    if not answer:
        match = re.search(r"(?:正确答案|答案)\s*[:：是为]?\s*([^\n。；;]{1,120})", body)
        if match:
            answer = match.group(1).strip()

    if not answer:
        stripped = body.strip()
        if re.fullmatch(r"[A-Ha-h]{1,8}", stripped):
            answer = stripped

    if not answer:
        answer = body.strip()[:200]

    return answer.strip(), max(0.0, min(1.0, confidence)), reason.strip()[:500]


def _retryable_status(status: int) -> bool:
    return status in {408, 409, 425, 429} or status >= 500


def _http_error_hint(status: int, body: str) -> str:
    snippet = (body or "").strip().replace("\n", " ")[:240]
    if status in {401, 403}:
        return f"AI 鉴权失败（{status}）：请检查 AI_API_KEY。{snippet}"
    if status == 404:
        return f"AI 接口不存在（404）：请检查 AI_BASE_URL 与 AI_MODEL。{snippet}"
    if status == 429:
        return f"AI 触发限流（429）：请调小 AI_CONCURRENCY 或稍后重试。{snippet}"
    if status == 400:
        return f"AI 请求被拒绝（400）：{snippet}"
    return f"AI 接口返回 HTTP {status}：{snippet}"


# --------------------------------------------------------------------------
# app/service.py
# --------------------------------------------------------------------------

@dataclass
class SearchQuery:
    title: str
    options_text: str = ""
    qtype: str = ""
    images: list[str] = field(default_factory=list)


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
        if self.settings.auto_save_ai and key and (not query.images or self.settings.ai_vision):
            self.db.upsert(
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


# --------------------------------------------------------------------------
# app/ocs.py
# --------------------------------------------------------------------------

# handler 必须是"返回一个函数"的代码字符串。
OCS_HANDLER = r"""return (res) => {
  if (!res) return undefined;
  if (res.code !== 1 || !res.answer) {
    return res.msg ? [res.msg, undefined] : undefined;
  }
  var list = (res.results && res.results.length)
    ? res.results
    : [{ question: res.question, answer: res.answer, source: res.source }];
  var out = [];
  for (var i = 0; i < list.length; i++) {
    var item = list[i] || {};
    var answer = item.answer;
    if (answer === undefined || answer === null || answer === '') continue;
    var extra = item.source === 'ai' ? { ai: true } : undefined;
    out.push([item.question || undefined, String(answer), extra]);
  }
  if (!out.length) return [res.question || undefined, String(res.answer)];
  return out;
}"""


def _value(payload: dict, keys: tuple[str, ...]):
    for key in keys:
        if key in payload and payload[key] is not None:
            return payload[key]
    return None


def _payload_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        joined = "\n".join(str(item) for item in value).strip()
        return "" if is_empty_value(joined) else joined
    text = str(value).strip()
    return "" if is_empty_value(text) else text


def _options(value) -> tuple[str, list[str]]:
    if value is None:
        return "", []

    if isinstance(value, (list, tuple)):
        items = [str(item).strip() for item in value if str(item).strip()]
        return "\n".join(items), items

    text = str(value).strip()
    if not text or is_empty_value(text):
        return "", []

    if text.startswith("[") and text.endswith("]"):
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, list):
            items = [str(item).strip() for item in parsed if str(item).strip()]
            return "\n".join(items), items

    return text, split_options(text)


def _images(value) -> list[str]:
    raw: object = value

    if isinstance(value, str):
        text = value.strip()
        if not text or is_empty_value(text):
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except (ValueError, TypeError):
                parsed = None
            raw = parsed if isinstance(parsed, list) else [text]
        else:
            raw = [text]

    if not isinstance(raw, (list, tuple)):
        return []

    result: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if not text or is_empty_value(text):
            continue
        if text.startswith("data:image") or text.startswith("http://") or text.startswith("https://"):
            result.append(text)

    return result[:6]


def parse_search_payload(payload: dict) -> SearchQuery:
    title = _payload_text(_value(payload, ("title", "question", "q", "text")))
    options_text, _ = _options(_value(payload, ("options", "option", "choices")))
    qtype = normalize_qtype(_value(payload, ("type", "qtype", "questionType", "question_type")))

    images = _images(_value(payload, ("images", "image")))
    title, embedded = extract_data_urls(title)
    if embedded:
        images = list(dict.fromkeys(images + embedded))[:6]

    return SearchQuery(
        title=title.strip(),
        options_text=options_text,
        qtype=qtype,
        images=images,
    )


def build_ocs_response(outcome: Outcome) -> dict:
    if not outcome.hit or not outcome.answer:
        return {
            "code": 0,
            "msg": outcome.msg or "",
            "question": outcome.question,
            "answer": "",
            "source": "",
            "confidence": 0.0,
            "model": outcome.model,
            "latency_ms": outcome.latency_ms,
            "results": [],
        }

    results: list[dict] = []
    for item in outcome.candidates or []:
        answer = str(item.get("answer") or "").strip()
        if not answer:
            continue
        results.append(
            {
                "question": str(item.get("question") or outcome.question),
                "answer": answer,
                "source": str(item.get("source") or outcome.source),
                "score": float(item.get("score") or 0.0),
                "type": str(item.get("type") or outcome.qtype),
            }
        )

    if not results:
        results = [
            {
                "question": outcome.question,
                "answer": outcome.answer,
                "source": outcome.source,
                "score": round(outcome.score, 4),
                "type": outcome.qtype,
            }
        ]

    return {
        "code": 1,
        "msg": "ok",
        "question": outcome.question,
        "answer": outcome.answer,
        "source": outcome.source,
        "confidence": round(float(outcome.confidence or 0.0), 4),
        "model": outcome.model,
        "latency_ms": outcome.latency_ms,
        "results": results,
    }


def build_ocs_config(base_url: str, token: str = "", request_type: str = "GM_xmlhttpRequest") -> list[dict]:
    base = (base_url or "http://127.0.0.1:8000").rstrip("/")
    url = base + "/ocs/search"

    # 令牌放请求头，避免出现在 Nginx / 反代的访问日志和 URL 里
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Token"] = token

    if request_type not in {"fetch", "GM_xmlhttpRequest"}:
        request_type = "GM_xmlhttpRequest"

    return [
        {
            "name": "AI题库-本地服务",
            "homepage": base + "/admin",
            "url": url,
            "method": "post",
            "type": request_type,
            "contentType": "json",
            "responseType": "json",
            "headers": headers,
            "data": {
                "title": "${title}",
                "options": "${options}",
                "type": "${type}",
                "images": {"handler": "return (env) => env.images || [];"},
            },
            "handler": OCS_HANDLER,
        }
    ]


# --------------------------------------------------------------------------
# app/importer.py
# --------------------------------------------------------------------------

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


# --------------------------------------------------------------------------
# app/main.py
# --------------------------------------------------------------------------

WEB_DIR = BASE / "web"
# 单文件版由 build_single.py 把管理页整段注入到这里；包结构运行时为空，直接读 web/admin.html
ADMIN_HTML_FALLBACK = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OCS AI 题库 · 控制台</title>
<style>
  * { box-sizing: border-box; }
  :root {
    --bg: #f3f5fa;
    --card: #ffffff;
    --line: #e4e8f1;
    --text: #172033;
    --muted: #6b7689;
    --brand: #2f6bff;
    --brand-soft: #eaf0ff;
    --ok: #15803d;
    --ok-soft: #e7f6ec;
    --warn: #b45309;
    --warn-soft: #fdf3e2;
    --err: #b91c1c;
    --err-soft: #fdeaea;
    --radius: 12px;
  }
  html, body { margin: 0; }
  body {
    background: var(--bg);
    color: var(--text);
    font: 14px/1.65 "Segoe UI", "Microsoft YaHei", system-ui, -apple-system, sans-serif;
  }
  h1, h2, h3 { margin: 0; font-weight: 650; }
  .top {
    display: flex; align-items: center; justify-content: space-between; gap: 16px;
    padding: 16px 28px; background: #fff; border-bottom: 1px solid var(--line);
  }
  .brand { display: flex; align-items: center; gap: 12px; }
  .logo {
    width: 38px; height: 38px; border-radius: 11px; display: grid; place-items: center;
    background: linear-gradient(135deg, #2f6bff, #7aa2ff); color: #fff; font-weight: 800;
  }
  .brand h1 { font-size: 17px; letter-spacing: .2px; }
  .sub { margin: 0; color: var(--muted); font-size: 12px; }
  .top-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .pill {
    padding: 4px 10px; border-radius: 999px; background: var(--brand-soft); color: var(--brand);
    font-size: 12px; font-weight: 600;
  }
  .pill.ok { background: var(--ok-soft); color: var(--ok); }
  .pill.off { background: var(--warn-soft); color: var(--warn); }
  .tabs {
    display: flex; gap: 6px; padding: 10px 24px 0; background: #fff;
    border-bottom: 1px solid var(--line); overflow-x: auto;
  }
  .tab {
    border: 0; background: none; padding: 10px 14px; border-radius: 9px 9px 0 0;
    color: var(--muted); font-size: 14px; cursor: pointer; white-space: nowrap;
  }
  .tab:hover { color: var(--text); background: #f6f8fd; }
  .tab.active { color: var(--brand); background: var(--brand-soft); font-weight: 600; }
  main { max-width: 1180px; margin: 0 auto; padding: 22px 20px 60px; }
  .panel { display: none; }
  .panel.active { display: block; }
  .card {
    background: var(--card); border: 1px solid var(--line); border-radius: var(--radius);
    padding: 18px 20px; margin-bottom: 16px; box-shadow: 0 1px 2px rgba(23, 32, 51, .04);
  }
  .card h2 { font-size: 15px; margin-bottom: 12px; }
  .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; margin-bottom: 16px; }
  .stat {
    background: var(--card); border: 1px solid var(--line); border-radius: var(--radius);
    padding: 14px 16px; display: flex; flex-direction: column; gap: 2px;
  }
  .stat .label { color: var(--muted); font-size: 12px; }
  .stat strong { font-size: 24px; font-weight: 700; letter-spacing: .5px; }
  .stat .hint { color: var(--muted); font-size: 12px; }
  .kv { margin: 0; }
  .kv > div { display: flex; gap: 12px; padding: 7px 0; border-bottom: 1px dashed var(--line); }
  .kv > div:last-child { border-bottom: 0; }
  .kv dt { width: 130px; flex: none; color: var(--muted); }
  .kv dd { margin: 0; word-break: break-all; }
  .row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin: 10px 0; }
  label.block { display: block; margin: 12px 0; color: var(--muted); font-size: 13px; }
  label.block input, label.block textarea, .row input, .row select, textarea {
    width: 100%; margin-top: 6px; padding: 9px 11px; border: 1px solid var(--line);
    border-radius: 9px; font: inherit; color: var(--text); background: #fbfcff; outline: none;
  }
  label.block input:focus, textarea:focus, .row input:focus { border-color: var(--brand); background: #fff; }
  textarea { resize: vertical; }
  .row input { width: auto; min-width: 240px; margin-top: 0; }
  .row select { width: auto; margin-top: 0; }
  .check { display: flex; align-items: center; gap: 7px; color: var(--muted); font-size: 13px; }
  .check input { width: auto; margin: 0; }
  #a-max { width: 96px; }
  .btn {
    border: 1px solid var(--line); background: #fff; color: var(--text);
    padding: 8px 14px; border-radius: 9px; font: inherit; cursor: pointer;
  }
  .btn:hover { border-color: #c8d3ea; }
  .btn.primary { background: var(--brand); border-color: var(--brand); color: #fff; font-weight: 600; }
  .btn.primary:hover { filter: brightness(1.05); }
  .btn.ghost { background: #f7f9fe; }
  .btn.danger { color: var(--err); border-color: #f3c8c8; background: #fff; }
  .btn.danger:hover { background: var(--err-soft); }
  .btn:disabled { opacity: .55; cursor: not-allowed; }
  .btn.tiny { padding: 3px 9px; font-size: 12px; border-radius: 7px; }
  .muted { color: var(--muted); font-size: 13px; }
  .hint { color: var(--muted); font-size: 12px; }
  .table-wrap { overflow-x: auto; margin-top: 8px; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--line); vertical-align: top; }
  th { color: var(--muted); font-weight: 600; white-space: nowrap; background: #fafbff; }
  td.q { max-width: 460px; }
  .clamp { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
  .badge { padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 600; white-space: nowrap; }
  .badge.bank { background: var(--brand-soft); color: var(--brand); }
  .badge.ai { background: #f3ebff; color: #7c3aed; }
  .badge.ok { background: var(--ok-soft); color: var(--ok); }
  .badge.no { background: var(--err-soft); color: var(--err); }
  .answer-box {
    margin-top: 14px; padding: 16px; border-radius: var(--radius);
    background: linear-gradient(135deg, #f8faff, #eef3ff); border: 1px solid #dbe5ff;
  }
  .answer-box .head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .answer-box .answer { font-size: 26px; font-weight: 700; color: #12307a; margin: 8px 0 2px; word-break: break-all; }
  .alert { margin-top: 14px; padding: 12px 14px; border-radius: 10px; font-size: 13px; }
  .alert.warn { background: var(--warn-soft); color: var(--warn); }
  .alert.err { background: var(--err-soft); color: var(--err); }
  pre.code {
    background: #0f172a; color: #e2e8f0; padding: 16px; border-radius: var(--radius);
    overflow: auto; max-height: 460px; font-size: 12.5px; line-height: 1.55; margin: 12px 0;
  }
  .steps { margin: 0; padding-left: 20px; color: var(--muted); }
  .steps li { margin: 5px 0; }
  .toast {
    position: fixed; left: 50%; bottom: 26px; transform: translateX(-50%) translateY(20px);
    background: #111827; color: #fff; padding: 10px 18px; border-radius: 10px;
    font-size: 13px; opacity: 0; pointer-events: none; transition: all .2s ease; z-index: 50;
  }
  .toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }
  .toast.err { background: var(--err); }
  .toast.warn { background: var(--warn); }
  .toast.ok { background: var(--ok); }
  .pager { justify-content: space-between; }
  .empty { padding: 22px; text-align: center; color: var(--muted); }
  .raw summary { cursor: pointer; color: var(--brand); font-size: 13px; }
  .raw pre { background: #f7f9fe; border: 1px solid var(--line); padding: 10px; border-radius: 8px; white-space: pre-wrap; }
  @media (max-width: 640px) {
    .top { padding: 12px 14px; }
    main { padding: 16px 12px 50px; }
    .kv dt { width: 96px; }
  }
</style>
</head>
<body>

<header class="top">
  <div class="brand">
    <span class="logo">Q</span>
    <div>
      <h1>OCS AI 题库</h1>
      <p class="sub">本地题库优先 · AI 兜底 · 答案自动入库</p>
    </div>
  </div>
  <div class="top-actions">
    <span class="pill" id="ai-pill">检测中…</span>
    <button class="btn ghost" id="token-btn">令牌</button>
    <button class="btn ghost" id="refresh-btn">刷新</button>
  </div>
</header>

<nav class="tabs">
  <button class="tab active" data-tab="dash">概览</button>
  <button class="tab" data-tab="search">搜题测试</button>
  <button class="tab" data-tab="import">导入题库</button>
  <button class="tab" data-tab="bank">题库管理</button>
  <button class="tab" data-tab="logs">调用日志</button>
  <button class="tab" data-tab="ai">AI 设置</button>
  <button class="tab" data-tab="connect">接入 OCS</button>
</nav>

<main>
  <section class="panel active" id="panel-dash">
    <div class="cards" id="cards"></div>
    <div class="card">
      <h2>运行状态</h2>
      <dl class="kv" id="status"></dl>
      <div class="row">
        <button class="btn ghost" id="ping-btn">测试 AI 连通性</button>
        <span class="hint" id="ping-info">会真实发一次请求，消耗少量 token</span>
      </div>
      <p class="hint">AI 未启用或要换 Key？到「AI 设置」里填写，保存后立即生效，不用重启服务。</p>
    </div>
  </section>

  <section class="panel" id="panel-search">
    <div class="card">
      <h2>搜题测试</h2>
      <label class="block">题目
        <input id="s-title" placeholder="粘贴题干，例如：1+2 等于几？（ ）">
      </label>
      <label class="block">选项（可留空）
        <textarea id="s-options" rows="4" placeholder="A. 1&#10;B. 2&#10;C. 3&#10;D. 4"></textarea>
      </label>
      <div class="row">
        <label class="muted" for="s-type">题型</label>
        <select id="s-type">
          <option value="">自动判断</option>
          <option value="single">单选</option>
          <option value="multiple">多选</option>
          <option value="judgement">判断</option>
          <option value="completion">填空</option>
          <option value="essay">简答</option>
        </select>
        <button class="btn primary" id="s-btn">搜索</button>
        <span class="hint">与 OCS 走的是同一条链路：先查本地题库，未命中再问 AI</span>
      </div>
      <div id="s-result"></div>
    </div>
  </section>

  <section class="panel" id="panel-import">
    <div class="card">
      <h2>导入题库</h2>
      <p class="hint">
        支持三种格式：① 每行 <code>题目----答案</code>；② JSON 数组
        <code>[{"question":"题目","answer":"A","options":"A. 1\nB. 2","type":"single"}]</code>；
        ③ JSON 二维数组 <code>[["题目","答案"]]</code>。重复题目会按归一化题干覆盖更新。
      </p>
      <textarea id="i-text" rows="14" placeholder="1+2 等于几？----B&#10;中华人民共和国的首都是？----北京&#10;水在标准大气压下的沸点是多少？----100℃"></textarea>
      <div class="row">
        <button class="btn primary" id="i-btn">开始导入</button>
        <span class="muted" id="i-info"></span>
      </div>
    </div>
  </section>

  <section class="panel" id="panel-bank">
    <div class="card">
      <h2>题库管理</h2>
      <div class="row">
        <input id="b-key" placeholder="按题干搜索">
        <button class="btn ghost" id="b-search">搜索</button>
        <button class="btn ghost" id="b-export">导出 JSON</button>
        <button class="btn danger" id="b-purge">清空 AI 缓存</button>
        <span class="muted" id="b-info"></span>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr><th>ID</th><th>题目</th><th>答案</th><th>题型</th><th>来源</th><th>命中</th><th>更新时间</th><th>操作</th></tr>
          </thead>
          <tbody id="b-body"></tbody>
        </table>
      </div>
      <div class="row pager">
        <button class="btn ghost" id="b-prev">上一页</button>
        <span class="muted" id="b-page">-</span>
        <button class="btn ghost" id="b-next">下一页</button>
      </div>
    </div>
  </section>

  <section class="panel" id="panel-logs">
    <div class="card">
      <h2>调用日志</h2>
      <div class="row">
        <button class="btn ghost" id="l-refresh">刷新</button>
        <button class="btn danger" id="l-clear">清空日志</button>
        <span class="muted">只保留最近 100 条，日志用于排查「为什么没答上」</span>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr><th>时间</th><th>题目</th><th>结果</th><th>来源</th><th>分</th><th>耗时</th><th>答案 / 错误</th></tr>
          </thead>
          <tbody id="l-body"></tbody>
        </table>
      </div>
    </div>
  </section>

  <section class="panel" id="panel-ai">
    <div class="card">
      <h2>AI 设置</h2>
      <p class="hint">
        保存后立即生效，并写回项目根目录的 <code>.env</code>，重启后依然有效。
        也可以直接编辑 <code>.env</code>，回到这里点「重新读取 .env」，不用重启服务。
      </p>
      <label class="block">接口地址（AI_BASE_URL）
        <input id="a-base" placeholder="https://api.deepseek.com">
      </label>
      <label class="block">API Key（已保存时留空表示不修改）
        <input id="a-key" type="password" autocomplete="new-password" placeholder="sk-...">
      </label>
      <label class="block">模型（AI_MODEL）
        <input id="a-model" placeholder="deepseek-chat">
      </label>
      <div class="row">
        <label class="check">思考模式
          <select id="a-thinking">
            <option value="auto">跟随接口默认</option>
            <option value="off">关闭（最省）</option>
            <option value="low">低</option>
            <option value="medium">中</option>
            <option value="high">高</option>
          </select>
        </label>
        <label class="check">最大输出 tokens
          <input id="a-max" type="number" min="64" max="8192" step="64">
        </label>
      </div>
      <p class="hint">
        关闭思考对 Qwen3（百炼）、OpenRouter、GPT-5 等有效；DeepSeek 的 deepseek-chat 本身不思考，deepseek-reasoner 无法关闭。
        接口不认识这些参数时会自动退回默认，不影响答题。
      </p>
      <div class="row">
        <label class="check"><input type="checkbox" id="a-vision"> 图片题把 base64 交给视觉模型</label>
        <span class="muted" id="a-key-state"></span>
      </div>
      <div class="row">
        <button class="btn primary" id="a-save">保存并生效</button>
        <button class="btn ghost" id="a-reload">重新读取 .env</button>
        <button class="btn ghost" id="a-ping">测试连通性</button>
        <span class="hint" id="a-info"></span>
      </div>
    </div>
  </section>

  <section class="panel" id="panel-connect">
    <div class="card">
      <h2>接入 OCS 网课助手</h2>
      <ol class="steps">
        <li>OCS 悬浮窗 → <b>通用</b> → <b>⚙️ 全局设置</b> → <b>题库配置</b>。</li>
        <li>把下面整段 JSON 粘贴进去 → 点「应用」→ 弹窗提示成功后刷新网课页面。</li>
        <li>用 <b>通用 → 🌐 在线搜题</b> 试一道题，结果带「AI」标签说明走的是 AI，秒回说明命中本地题库。</li>
        <li>默认用 <code>GM_xmlhttpRequest</code>，OCS 5.4 已内置 <code>127.0.0.1 / localhost</code> 白名单；若改成局域网 IP，需要在脚本头部加 <code>@connect 你的IP</code>，或安装「全域名通用版本」。</li>
      </ol>
      <pre class="code" id="c-code">加载中…</pre>
      <div class="row">
        <button class="btn primary" id="c-copy">复制配置</button>
        <button class="btn ghost" id="c-refresh">重新生成</button>
        <span class="hint" id="c-info"></span>
      </div>
    </div>
  </section>
</main>

<div id="toast" class="toast"></div>

<script>
(function () {
  'use strict';

  var TOKEN_KEY = 'ocs_bank_token';
  var state = { page: 1, pageSize: 20, keyword: '', tab: 'dash', configText: '' };

  function el(id) { return document.getElementById(id); }

  function token() { return localStorage.getItem(TOKEN_KEY) || ''; }

  function escapeHtml(value) {
    return String(value === null || value === undefined ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function pct(part, total) {
    var p = Number(part || 0);
    var t = Number(total || 0);
    if (!t) return '0%';
    return (p * 100 / t).toFixed(0) + '%';
  }

  var toastTimer = null;
  function toast(message, kind) {
    var box = el('toast');
    box.textContent = message;
    box.className = 'toast show ' + (kind || '');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { box.className = 'toast'; }, 2800);
  }

  async function api(path, options, retried) {
    var opts = Object.assign({}, options || {});
    opts.headers = Object.assign({}, opts.headers || {});
    var t = token();
    if (t) opts.headers['X-Token'] = t;

    var resp;
    try {
      resp = await fetch(path, opts);
    } catch (err) {
      throw new Error('无法连接后端：' + err.message);
    }

    if (resp.status === 401 && !retried) {
      var input = window.prompt('请输入访问令牌 TOKEN（.env 里的 TOKEN；留空表示没设置）', '');
      if (input !== null) {
        localStorage.setItem(TOKEN_KEY, input.trim());
        return api(path, options, true);
      }
    }

    var text = await resp.text();
    var data = null;
    try { data = text ? JSON.parse(text) : null; } catch (err) { data = { raw: text }; }

    if (!resp.ok) {
      var msg = (data && (data.detail || data.msg)) || ('HTTP ' + resp.status);
      throw new Error(msg);
    }
    return data;
  }

  // ---------------------------------------------------------------- 概览

  async function loadDash() {
    var data = await api('/api/stats');
    var today = data.today || {};
    var aiCount = (data.sources && data.sources.ai) || 0;

    var cards = [
      { label: '题库总量', value: data.bank_size || 0, hint: '条题目' },
      { label: 'AI 生成', value: aiCount, hint: '条已入库' },
      { label: '今日请求', value: today.queries || 0, hint: '次' },
      { label: '今日命中', value: today.hits || 0, hint: '次' },
      { label: '题库命中率', value: pct(today.bank_hits, today.queries), hint: '不含 AI 兜底' },
      { label: 'AI 作答', value: today.ai_answers || 0, hint: '次' }
    ];

    el('cards').innerHTML = cards.map(function (item) {
      return '<div class="stat"><span class="label">' + escapeHtml(item.label) + '</span>' +
        '<strong>' + escapeHtml(item.value) + '</strong>' +
        '<span class="hint">' + escapeHtml(item.hint) + '</span></div>';
    }).join('');

    var ai = data.ai || {};
    var pill = el('ai-pill');
    if (ai.enabled) {
      pill.className = 'pill ok';
      pill.textContent = 'AI 已启用 · ' + (ai.model || '');
    } else {
      pill.className = 'pill off';
      pill.textContent = 'AI 未启用';
    }

    var rows = [
      ['服务版本', data.version || '-'],
      ['AI 状态', ai.enabled ? '已启用' : '未启用（本地题库照常工作）'],
      ['模型', ai.model || '-'],
      ['接口地址', ai.base_url || '-'],
      ['图片解析', ai.vision ? '开启' : '关闭'],
      ['自动入库', ai.auto_save ? '开启' : '关闭'],
      ['匹配阈值', String(data.match_threshold || '')],
      ['索引条数', String(data.index_size || 0)],
      ['访问令牌', data.token_required ? '已启用' : '未设置']
    ];

    el('status').innerHTML = rows.map(function (row) {
      return '<div><dt>' + escapeHtml(row[0]) + '</dt><dd>' + escapeHtml(row[1]) + '</dd></div>';
    }).join('');
  }

  async function pingAI(infoId, buttonId) {
    var info = el(infoId);
    var btn = buttonId ? el(buttonId) : null;
    if (btn) btn.disabled = true;
    info.textContent = '请求中…';
    try {
      var data = await api('/api/ai/ping', { method: 'POST' });
      if (data.ok) {
        info.textContent = '连通正常：' + data.answer + '（' + data.model + '，' + data.latency_ms + 'ms）';
        toast('AI 连通正常', 'ok');
      } else {
        info.textContent = data.error || 'AI 未启用';
        toast('AI 不可用', 'err');
      }
    } catch (err) {
      info.textContent = err.message;
      toast(err.message, 'err');
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  // ---------------------------------------------------------------- AI 设置

  function applyAIState(data) {
    el('a-key').value = '';
    el('a-key').placeholder = data.api_key_set
      ? '已保存：' + data.api_key_masked + '（留空不修改）'
      : 'sk-...';
    el('a-key-state').textContent = (data.enabled ? 'AI 已启用' : 'AI 未启用') +
      ' · ' + (data.chat_url || '');
  }

  async function loadAISettings() {
    var data = await api('/api/settings/ai');
    el('a-base').value = data.base_url || '';
    el('a-model').value = data.model || '';
    el('a-vision').checked = !!data.vision;
    el('a-thinking').value = data.thinking || 'auto';
    el('a-max').value = data.max_tokens || 1024;
    applyAIState(data);
    el('a-info').textContent = '';
  }

  async function saveAISettings() {
    var btn = el('a-save');
    btn.disabled = true;
    try {
      var data = await api('/api/settings/ai', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          base_url: el('a-base').value.trim(),
          model: el('a-model').value.trim(),
          api_key: el('a-key').value.trim(),
          vision: el('a-vision').checked,
          thinking: el('a-thinking').value,
          max_tokens: Number(el('a-max').value) || 1024
        })
      });
      applyAIState(data);
      el('a-info').textContent = '已保存到 ' + data.env_file + '，立即生效';
      toast('AI 设置已生效', 'ok');
      loadDash().catch(function () {});
    } catch (err) {
      toast(err.message, 'err');
    } finally {
      btn.disabled = false;
    }
  }

  async function reloadAISettings() {
    var btn = el('a-reload');
    btn.disabled = true;
    try {
      var data = await api('/api/settings/reload', { method: 'POST' });
      el('a-base').value = data.base_url || '';
      el('a-model').value = data.model || '';
      el('a-vision').checked = !!data.vision;
      el('a-thinking').value = data.thinking || 'auto';
      el('a-max').value = data.max_tokens || 1024;
      applyAIState(data);
      el('a-info').textContent = '已从 ' + data.env_file + ' 重新读取';
      toast('已重新读取 .env', 'ok');
      loadDash().catch(function () {});
    } catch (err) {
      toast(err.message, 'err');
    } finally {
      btn.disabled = false;
    }
  }

  // ---------------------------------------------------------------- 搜题

  function renderSearch(data) {
    var box = el('s-result');
    if (!data.hit) {
      box.innerHTML = '<div class="alert warn">未命中：' + escapeHtml(data.msg || '题库和 AI 都没有给出答案') + '</div>';
      return;
    }

    var isAI = data.source === 'ai';
    var html = '<div class="answer-box">' +
      '<div class="head">' +
      '<span class="badge ' + (isAI ? 'ai' : 'bank') + '">' + (isAI ? 'AI 作答' : '本地题库') + '</span>' +
      '<span class="muted">匹配度 ' + (Number(data.score || 0) * 100).toFixed(1) + '% · 置信度 ' +
      (Number(data.confidence || 0) * 100).toFixed(0) + '% · ' + (data.latency_ms || 0) + ' ms</span>' +
      '</div>' +
      '<div class="answer">' + escapeHtml(data.answer) + '</div>';

    if (isAI && data.ai_reason) {
      html += '<div class="muted">' + escapeHtml(data.ai_reason) + '</div>';
    }
    html += '</div>';

    var rows = (data.candidates || []).map(function (item) {
      return '<tr><td class="q"><div class="clamp">' + escapeHtml(item.question) + '</div></td>' +
        '<td><b>' + escapeHtml(item.answer) + '</b></td>' +
        '<td>' + escapeHtml(item.source) + '</td>' +
        '<td>' + Number(item.score || 0).toFixed(3) + '</td></tr>';
    }).join('');

    if (rows) {
      html += '<div class="table-wrap"><table><thead><tr><th>候选题目</th><th>答案</th><th>来源</th><th>分数</th></tr></thead><tbody>' + rows + '</tbody></table></div>';
    }

    if (data.ai_raw) {
      html += '<details class="raw"><summary>查看 AI 原始输出</summary><pre>' + escapeHtml(data.ai_raw) + '</pre></details>';
    }

    box.innerHTML = html;
  }

  async function doSearch() {
    var title = el('s-title').value.trim();
    if (!title) { toast('先填题目', 'warn'); return; }
    el('s-btn').disabled = true;
    try {
      var data = await api('/api/search', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          title: title,
          options: el('s-options').value,
          type: el('s-type').value
        })
      });
      renderSearch(data);
    } catch (err) {
      toast(err.message, 'err');
    } finally {
      el('s-btn').disabled = false;
    }
  }

  // ---------------------------------------------------------------- 导入

  async function doImport() {
    var text = el('i-text').value;
    if (!text.trim()) { toast('先粘贴题库内容', 'warn'); return; }
    el('i-btn').disabled = true;
    try {
      var data = await api('/api/questions/import', {
        method: 'POST',
        headers: { 'Content-Type': 'text/plain; charset=utf-8' },
        body: text
      });
      el('i-info').textContent = '解析 ' + data.parsed + ' 条，新增 ' + data.added + ' 条，更新 ' +
        data.updated + ' 条，跳过 ' + data.skipped + ' 条，当前共 ' + data.bank_size + ' 条';
      toast('导入完成', 'ok');
      loadDash().catch(function () {});
    } catch (err) {
      toast(err.message, 'err');
    } finally {
      el('i-btn').disabled = false;
    }
  }

  // ---------------------------------------------------------------- 题库

  async function loadBank() {
    var params = new URLSearchParams();
    params.set('page', state.page);
    params.set('page_size', state.pageSize);
    params.set('q', state.keyword);

    var data = await api('/api/questions?' + params.toString());
    state.page = data.page;
    el('b-info').textContent = '共 ' + data.total + ' 条';

    if (!data.items.length) {
      el('b-body').innerHTML = '<tr><td colspan="8"><div class="empty">暂无题目</div></td></tr>';
    } else {
      el('b-body').innerHTML = data.items.map(function (item) {
        return '<tr>' +
          '<td>' + item.id + '</td>' +
          '<td class="q"><div class="clamp" title="' + escapeHtml(item.question) + '">' + escapeHtml(item.question) + '</div></td>' +
          '<td><b>' + escapeHtml(item.answer) + '</b></td>' +
          '<td>' + escapeHtml(item.qtype || '-') + '</td>' +
          '<td>' + escapeHtml(item.source || '-') + '</td>' +
          '<td>' + item.hits + '</td>' +
          '<td class="muted">' + escapeHtml((item.updated_at || '').replace('T', ' ').slice(0, 16)) + '</td>' +
          '<td><button class="btn tiny danger" data-del="' + item.id + '">删除</button></td>' +
          '</tr>';
      }).join('');
    }

    el('b-page').textContent = '第 ' + data.page + ' / ' + data.pages + ' 页';
    el('b-prev').disabled = data.page <= 1;
    el('b-next').disabled = data.page >= data.pages;
  }

  async function deleteQuestion(id) {
    if (!window.confirm('确定删除这道题？')) return;
    try {
      await api('/api/questions/' + id, { method: 'DELETE' });
      toast('已删除', 'ok');
      loadBank().catch(function () {});
      loadDash().catch(function () {});
    } catch (err) {
      toast(err.message, 'err');
    }
  }

  async function purgeAI() {
    if (!window.confirm('确定清空所有 AI 生成的题目？人工导入的题目不受影响。')) return;
    try {
      var data = await api('/api/questions/purge-ai', { method: 'POST' });
      toast('已清空 ' + data.deleted + ' 条 AI 缓存', 'ok');
      loadBank().catch(function () {});
      loadDash().catch(function () {});
    } catch (err) {
      toast(err.message, 'err');
    }
  }

  async function exportBank() {
    try {
      var data = await api('/api/questions/export');
      var blob = new Blob([JSON.stringify(data.items, null, 2)], { type: 'application/json' });
      var link = document.createElement('a');
      link.href = URL.createObjectURL(blob);
      link.download = 'ocs-ai-bank.json';
      link.click();
      setTimeout(function () { URL.revokeObjectURL(link.href); }, 1000);
      toast('已导出 ' + data.items.length + ' 条', 'ok');
    } catch (err) {
      toast(err.message, 'err');
    }
  }

  // ---------------------------------------------------------------- 日志

  async function loadLogs() {
    var data = await api('/api/logs?limit=100');
    if (!data.items.length) {
      el('l-body').innerHTML = '<tr><td colspan="7"><div class="empty">还没有调用记录</div></td></tr>';
      return;
    }
    el('l-body').innerHTML = data.items.map(function (item) {
      var extra = item.hit ? item.answer : (item.error || item.answer || '');
      return '<tr>' +
        '<td class="muted">' + escapeHtml((item.created_at || '').replace('T', ' ').slice(5, 19)) + '</td>' +
        '<td class="q"><div class="clamp">' + escapeHtml(item.question) + '</div></td>' +
        '<td><span class="badge ' + (item.hit ? 'ok' : 'no') + '">' + (item.hit ? '命中' : '未命中') + '</span></td>' +
        '<td>' + escapeHtml(item.source || '-') + '</td>' +
        '<td>' + Number(item.score || 0).toFixed(2) + '</td>' +
        '<td>' + item.latency_ms + 'ms</td>' +
        '<td class="q"><div class="clamp">' + escapeHtml(extra) + '</div></td>' +
        '</tr>';
    }).join('');
  }

  async function clearLogs() {
    if (!window.confirm('确定清空调用日志？')) return;
    try {
      await api('/api/logs/clear', { method: 'POST' });
      toast('日志已清空', 'ok');
      loadLogs().catch(function () {});
    } catch (err) {
      toast(err.message, 'err');
    }
  }

  // ---------------------------------------------------------------- 接入

  async function loadConfig() {
    el('c-code').textContent = '加载中…';
    try {
      var data = await api('/ocs/config');
      state.configText = JSON.stringify(data, null, 2);
      el('c-code').textContent = state.configText;
      el('c-info').textContent = 'URL：' + data[0].url;
    } catch (err) {
      el('c-code').textContent = err.message;
    }
  }

  async function copyConfig() {
    if (!state.configText) { toast('配置还没加载好', 'warn'); return; }
    try {
      await navigator.clipboard.writeText(state.configText);
      toast('已复制，去 OCS 题库配置里粘贴', 'ok');
    } catch (err) {
      toast('复制失败，请手动选中复制', 'err');
    }
  }

  // ---------------------------------------------------------------- 切换

  var loaders = {
    dash: loadDash,
    search: function () {},
    import: function () {},
    bank: loadBank,
    logs: loadLogs,
    ai: loadAISettings,
    connect: loadConfig
  };

  function switchTab(name) {
    state.tab = name;
    document.querySelectorAll('.tab').forEach(function (tab) {
      tab.classList.toggle('active', tab.dataset.tab === name);
    });
    document.querySelectorAll('.panel').forEach(function (panel) {
      panel.classList.toggle('active', panel.id === 'panel-' + name);
    });
    if (loaders[name]) {
      Promise.resolve().then(loaders[name]).catch(function (err) { toast(err.message, 'err'); });
    }
  }

  function refreshCurrent() {
    switchTab(state.tab);
  }

  // ---------------------------------------------------------------- 绑定

  function bind() {
    document.querySelectorAll('.tab').forEach(function (tab) {
      tab.addEventListener('click', function () { switchTab(tab.dataset.tab); });
    });

    el('refresh-btn').addEventListener('click', refreshCurrent);

    el('token-btn').addEventListener('click', function () {
      var input = window.prompt('访问令牌 TOKEN（留空表示清除）', token());
      if (input === null) return;
      localStorage.setItem(TOKEN_KEY, input.trim());
      toast(input.trim() ? '令牌已保存' : '令牌已清除', 'ok');
      refreshCurrent();
    });

    el('ping-btn').addEventListener('click', function () { pingAI('ping-info', 'ping-btn'); });
    el('a-save').addEventListener('click', saveAISettings);
    el('a-reload').addEventListener('click', reloadAISettings);
    el('a-ping').addEventListener('click', function () { pingAI('a-info', 'a-ping'); });
    el('s-btn').addEventListener('click', doSearch);
    el('i-btn').addEventListener('click', doImport);
    el('b-search').addEventListener('click', function () {
      state.keyword = el('b-key').value.trim();
      state.page = 1;
      loadBank().catch(function (err) { toast(err.message, 'err'); });
    });
    el('b-key').addEventListener('keydown', function (event) {
      if (event.key === 'Enter') {
        state.keyword = el('b-key').value.trim();
        state.page = 1;
        loadBank().catch(function (err) { toast(err.message, 'err'); });
      }
    });
    el('b-prev').addEventListener('click', function () {
      if (state.page > 1) { state.page -= 1; loadBank().catch(function (err) { toast(err.message, 'err'); }); }
    });
    el('b-next').addEventListener('click', function () {
      state.page += 1;
      loadBank().catch(function (err) { toast(err.message, 'err'); });
    });
    el('b-body').addEventListener('click', function (event) {
      var button = event.target.closest('[data-del]');
      if (button) deleteQuestion(button.dataset.del);
    });
    el('b-purge').addEventListener('click', purgeAI);
    el('b-export').addEventListener('click', exportBank);
    el('l-refresh').addEventListener('click', function () {
      loadLogs().catch(function (err) { toast(err.message, 'err'); });
    });
    el('l-clear').addEventListener('click', clearLogs);
    el('c-copy').addEventListener('click', copyConfig);
    el('c-refresh').addEventListener('click', loadConfig);
  }

  document.addEventListener('DOMContentLoaded', function () {
    bind();
    switchTab('dash');
  });
})();
</script>
</body>
</html>
"""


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
            "model": outcome.model,
            "msg": outcome.msg,
            "error": outcome.error,
            "ai_raw": outcome.ai_raw,
            "ai_reason": outcome.ai_reason,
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
    def api_questions(request: Request, page: int = 1, page_size: int = 20, q: str = ""):
        return request.app.state.db.list_questions(page=page, page_size=page_size, keyword=q)

    @app.get("/api/questions/export", dependencies=[Depends(require_token)])
    def api_export(request: Request):
        return {"items": request.app.state.db.export_all()}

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

        qtype = normalize_qtype(payload.get("type") or payload.get("qtype"))
        key = build_key(question, options_text)
        if not key:
            raise HTTPException(status_code=400, detail="题目归一化后为空，无法入库")

        database = request.app.state.db
        question_id, created = database.upsert(
            question=question,
            norm=key,
            title_norm=normalize_text(question),
            options_norm=normalize_options(options_text),
            answer=answer,
            qtype=qtype,
            options=options_text,
            source="manual",
            confidence=1.0,
        )
        return {"id": question_id, "created": created}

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



# ---------------------------------------------------------------------------
# 命令行入口
# ---------------------------------------------------------------------------


def _run() -> None:
    parser = argparse.ArgumentParser(description="OCS AI 题库（单文件版）")
    parser.add_argument("--host", default=os.environ.get("HOST") or "127.0.0.1", help="监听地址，默认 127.0.0.1")
    try:
        default_port = int(os.environ.get("PORT") or 8000)
    except ValueError:
        default_port = 8000
    parser.add_argument("--port", type=int, default=default_port, help="端口，默认 8000")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    args = parser.parse_args()

    display_host = "127.0.0.1" if args.host in {"0.0.0.0", "::", ""} else args.host
    url = f"http://{display_host}:{args.port}/admin"
    print("")
    print("  OCS AI 题库已启动：" + url)
    print("  首次使用：打开页面 →「AI 设置」填 API Key → 保存并生效")
    print("  按 Ctrl+C 停止")
    print("")

    if not args.no_browser and _has_desktop():
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


def _has_desktop() -> bool:
    """Linux 服务器通常没有图形界面，别去调用 xdg-open。"""
    if sys.platform.startswith("linux"):
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return True


if __name__ == "__main__":
    _run()
