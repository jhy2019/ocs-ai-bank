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
    "QTYPE_LABELS",
    "bigrams",
    "build_key",
    "extract_data_urls",
    "image_digest",
    "infer_qtype",
    "normalize_options",
    "normalize_qtype",
    "normalize_text",
    "qtype_label",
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

QTYPE_LABELS = {
    "single": "单选题",
    "multiple": "多选题",
    "judgement": "判断题",
    "completion": "填空题",
    "essay": "简答题",
}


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


def qtype_label(qtype: str) -> str:
    """题型的中文展示名；内部规范值仍使用 single/multiple/...。"""
    raw = str(qtype or "").strip()
    if not raw:
        return "未分类"
    normalized = normalize_qtype(raw)
    return QTYPE_LABELS.get(normalized, "未分类")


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
    raw_type = _value(payload, ("type", "qtype", "questionType", "question_type"))
    raw_qtype = ""
    if raw_type is not None and not is_empty_value(raw_type):
        raw_qtype = str(raw_type).strip()
    qtype = normalize_qtype(raw_type)

    images = _images(_value(payload, ("images", "image")))
    title, embedded = extract_data_urls(title)
    if embedded:
        images = list(dict.fromkeys(images + embedded))[:6]

    return SearchQuery(
        title=title.strip(),
        options_text=options_text,
        qtype=qtype,
        raw_qtype=raw_qtype,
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
<html lang="zh-CN" data-theme="light">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>OCS AI 题库 · MD3 控制台</title>
<style>
  :root {
    color-scheme: light;
    --md-primary: #4255b8;
    --md-on-primary: #ffffff;
    --md-primary-container: #dee1ff;
    --md-on-primary-container: #00105c;
    --md-secondary: #5c5d7a;
    --md-on-secondary: #ffffff;
    --md-secondary-container: #e1e0ff;
    --md-on-secondary-container: #191a35;
    --md-tertiary: #00696e;
    --md-on-tertiary: #ffffff;
    --md-tertiary-container: #9cf0f5;
    --md-on-tertiary-container: #002022;
    --md-error: #ba1a1a;
    --md-on-error: #ffffff;
    --md-error-container: #ffdad6;
    --md-on-error-container: #410002;
    --md-background: #fbf8ff;
    --md-on-background: #1b1b21;
    --md-surface: #fbf8ff;
    --md-on-surface: #1b1b21;
    --md-surface-variant: #e3e1ec;
    --md-on-surface-variant: #46464f;
    --md-surface-dim: #dbd9e0;
    --md-surface-bright: #fbf8ff;
    --md-surface-container-lowest: #ffffff;
    --md-surface-container-low: #f5f2fa;
    --md-surface-container: #efedf4;
    --md-surface-container-high: #e9e7ef;
    --md-surface-container-highest: #e4e1e9;
    --md-outline: #767680;
    --md-outline-variant: #c6c5d0;
    --md-inverse-surface: #303036;
    --md-inverse-on-surface: #f3eff7;
    --md-scrim: rgba(0, 0, 0, .32);
    --md-shadow: rgba(19, 19, 24, .16);
    --md-elevation-1: 0 1px 2px rgba(19, 19, 24, .10), 0 1px 3px 1px rgba(19, 19, 24, .06);
    --md-elevation-2: 0 1px 2px rgba(19, 19, 24, .12), 0 2px 6px 2px rgba(19, 19, 24, .08);
    --md-elevation-3: 0 4px 8px 3px rgba(19, 19, 24, .10), 0 1px 3px rgba(19, 19, 24, .14);
    --md-elevation-4: 0 6px 10px 4px rgba(19, 19, 24, .12), 0 2px 3px rgba(19, 19, 24, .14);
    --radius-card: 16px;
    --radius-dialog: 28px;
    --radius-pill: 9999px;
    --radius-field: 12px;
    --font-sans: "Segoe UI", "Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC", system-ui, -apple-system, sans-serif;
    --font-mono: "Cascadia Code", "SFMono-Regular", Consolas, "Liberation Mono", monospace;
  }

  html[data-theme="dark"] {
    color-scheme: dark;
    --md-primary: #b9c3ff;
    --md-on-primary: #0b1a6b;
    --md-primary-container: #293ca0;
    --md-on-primary-container: #dee1ff;
    --md-secondary: #c4c4e6;
    --md-on-secondary: #2d2e49;
    --md-secondary-container: #444560;
    --md-on-secondary-container: #e1e0ff;
    --md-tertiary: #80d4da;
    --md-on-tertiary: #00373a;
    --md-tertiary-container: #004f53;
    --md-on-tertiary-container: #9cf0f5;
    --md-error: #ffb4ab;
    --md-on-error: #690005;
    --md-error-container: #93000a;
    --md-on-error-container: #ffdad6;
    --md-background: #131318;
    --md-on-background: #e5e1e9;
    --md-surface: #131318;
    --md-on-surface: #e5e1e9;
    --md-surface-variant: #46464f;
    --md-on-surface-variant: #c6c5d0;
    --md-surface-dim: #131318;
    --md-surface-bright: #39383f;
    --md-surface-container-lowest: #0e0e13;
    --md-surface-container-low: #1b1b21;
    --md-surface-container: #1f1f25;
    --md-surface-container-high: #2a2930;
    --md-surface-container-highest: #35343b;
    --md-outline: #90909a;
    --md-outline-variant: #46464f;
    --md-inverse-surface: #e5e1e9;
    --md-inverse-on-surface: #303036;
    --md-scrim: rgba(0, 0, 0, .55);
    --md-shadow: rgba(0, 0, 0, .5);
    --md-elevation-1: 0 1px 2px rgba(0, 0, 0, .35), 0 1px 3px 1px rgba(0, 0, 0, .22);
    --md-elevation-2: 0 1px 2px rgba(0, 0, 0, .4), 0 2px 6px 2px rgba(0, 0, 0, .24);
    --md-elevation-3: 0 4px 10px 3px rgba(0, 0, 0, .38), 0 1px 3px rgba(0, 0, 0, .4);
    --md-elevation-4: 0 8px 14px 4px rgba(0, 0, 0, .4), 0 2px 3px rgba(0, 0, 0, .42);
  }

  * { box-sizing: border-box; }
  html, body { margin: 0; min-height: 100%; }
  html { scroll-behavior: smooth; }
  body {
    background: var(--md-background);
    color: var(--md-on-background);
    font: 14px/1.6 var(--font-sans);
    -webkit-font-smoothing: antialiased;
    transition: background-color .2s ease, color .2s ease;
  }
  body.modal-open { overflow: hidden; }
  button, input, select, textarea { font: inherit; color: inherit; }
  button { cursor: pointer; }
  button:disabled { cursor: not-allowed; opacity: .38; }
  a { color: var(--md-primary); }
  h1, h2, h3, h4 { margin: 0; font-weight: 650; letter-spacing: .01em; }
  p { margin: 0; }
  ::selection { background: var(--md-primary-container); color: var(--md-on-primary-container); }

  .ico { width: 20px; height: 20px; fill: none; stroke: currentColor; stroke-width: 1.9; stroke-linecap: round; stroke-linejoin: round; flex: none; }
  .ico.sm { width: 16px; height: 16px; }
  .ico.lg { width: 26px; height: 26px; }

  /* ------------------------------------------------------------ Drawer / Top bar */
  .drawer {
    position: fixed; inset: 0 auto 0 0; width: 268px; z-index: 30;
    display: flex; flex-direction: column; gap: 18px;
    padding: 22px 14px 18px;
    background: var(--md-surface-container-low);
    border-right: 1px solid var(--md-outline-variant);
    overflow-y: auto;
  }
  .brand { display: flex; align-items: center; gap: 12px; padding: 4px 10px 14px; }
  .brand-logo {
    width: 44px; height: 44px; border-radius: 14px; display: grid; place-items: center;
    background: var(--md-primary); color: var(--md-on-primary);
    box-shadow: var(--md-elevation-1);
  }
  .brand-logo .ico { width: 24px; height: 24px; stroke-width: 2.1; }
  .brand-title { font-size: 16px; font-weight: 750; line-height: 1.25; }
  .brand-sub { margin-top: 3px; color: var(--md-on-surface-variant); font-size: 11.5px; letter-spacing: .02em; }
  .nav-list { display: flex; flex-direction: column; gap: 4px; }
  .nav-item {
    position: relative; display: flex; align-items: center; gap: 14px;
    width: 100%; height: 52px; padding: 0 18px; border: 0;
    border-radius: var(--radius-pill); background: transparent;
    color: var(--md-on-surface-variant); font-size: 14px; font-weight: 550;
    text-align: left; transition: background-color .18s ease, color .18s ease;
  }
  .nav-item:hover { background: var(--md-surface-container-high); color: var(--md-on-surface); }
  .nav-item:focus-visible { outline: 3px solid var(--md-primary); outline-offset: 2px; }
  .nav-item.active { background: var(--md-secondary-container); color: var(--md-on-secondary-container); font-weight: 650; }
  .nav-item.active .ico { stroke-width: 2.2; }
  .drawer-foot {
    margin-top: auto; padding: 12px 14px 0; border-top: 1px solid var(--md-outline-variant);
    color: var(--md-on-surface-variant); font-size: 11.5px; line-height: 1.6;
  }

  .topbar {
    position: sticky; top: 0; z-index: 20;
    margin-left: 268px; min-height: 76px;
    display: flex; align-items: center; justify-content: space-between; gap: 16px;
    padding: 14px 28px;
    background: color-mix(in srgb, var(--md-surface) 88%, transparent);
    backdrop-filter: blur(14px);
    border-bottom: 1px solid var(--md-outline-variant);
  }
  .topbar-title { min-width: 0; }
  .topbar-title h1 { font-size: 21px; line-height: 1.25; }
  .page-sub { margin-top: 2px; color: var(--md-on-surface-variant); font-size: 12.5px; }
  .topbar-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; justify-content: flex-end; }

  .bottom-nav { display: none; }

  main { margin-left: 268px; padding: 24px 28px 72px; max-width: 1640px; }
  .panel { display: none; }
  .panel.active { display: block; animation: panel-in .2s ease; }
  @keyframes panel-in { from { opacity: 0; transform: translateY(5px); } to { opacity: 1; transform: translateY(0); } }

  /* ------------------------------------------------------------ Buttons / Chips */
  .btn {
    display: inline-flex; align-items: center; justify-content: center; gap: 7px;
    min-height: 40px; padding: 0 18px; border: 1px solid transparent;
    border-radius: var(--radius-pill); background: transparent; color: var(--md-primary);
    font-size: 13.5px; font-weight: 600; white-space: nowrap;
    transition: background-color .18s ease, box-shadow .18s ease, border-color .18s ease, color .18s ease, transform .12s ease;
  }
  .btn:hover:not(:disabled) { background: var(--md-surface-container-high); }
  .btn:active:not(:disabled) { transform: translateY(1px); }
  .btn:focus-visible, .icon-btn:focus-visible, .seg-btn:focus-visible, .q-link:focus-visible, .q-card:focus-visible, .compact-row:focus-visible, .nav-item:focus-visible {
    outline: 3px solid var(--md-primary); outline-offset: 2px;
  }
  .btn .ico { width: 18px; height: 18px; }
  .btn.filled { background: var(--md-primary); color: var(--md-on-primary); box-shadow: var(--md-elevation-1); }
  .btn.filled:hover:not(:disabled) { background: var(--md-primary); filter: brightness(1.06); box-shadow: var(--md-elevation-2); }
  .btn.tonal { background: var(--md-secondary-container); color: var(--md-on-secondary-container); }
  .btn.tonal:hover:not(:disabled) { background: var(--md-secondary-container); filter: brightness(.97); box-shadow: var(--md-elevation-1); }
  .btn.outlined { border-color: var(--md-outline); color: var(--md-primary); background: transparent; }
  .btn.outlined:hover:not(:disabled) { background: var(--md-primary-container); color: var(--md-on-primary-container); border-color: var(--md-primary); }
  .btn.ghost { color: var(--md-primary); background: transparent; }
  .btn.ghost:hover:not(:disabled) { background: var(--md-primary-container); color: var(--md-on-primary-container); }
  .btn.danger-ghost, .btn.danger { color: var(--md-error); }
  .btn.danger-ghost:hover:not(:disabled), .btn.danger:hover:not(:disabled) { background: var(--md-error-container); color: var(--md-on-error-container); }
  .btn.danger-tonal { background: var(--md-error-container); color: var(--md-on-error-container); }
  .btn.danger-tonal:hover:not(:disabled) { background: var(--md-error-container); filter: brightness(.97); box-shadow: var(--md-elevation-1); }
  .btn.small { min-height: 34px; padding: 0 13px; font-size: 12.5px; }
  .btn.tiny { min-height: 28px; padding: 0 10px; font-size: 11.5px; }
  .btn.icon-text .ico { width: 16px; height: 16px; }

  .icon-btn {
    width: 42px; height: 42px; padding: 0; border: 0; border-radius: 50%;
    display: inline-grid; place-items: center; background: transparent;
    color: var(--md-on-surface-variant);
    transition: background-color .18s ease, color .18s ease;
  }
  .icon-btn:hover { background: var(--md-surface-container-high); color: var(--md-on-surface); }
  .icon-btn.small { width: 32px; height: 32px; }
  .icon-btn.small .ico { width: 17px; height: 17px; }
  .icon-btn.danger-ghost:hover { background: var(--md-error-container); color: var(--md-on-error-container); }

  .chip {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 3px 10px; min-height: 26px; border-radius: var(--radius-pill);
    border: 1px solid transparent; font-size: 12px; font-weight: 600; line-height: 1.3;
    white-space: nowrap;
  }
  .chip.sm { min-height: 22px; padding: 1px 8px; font-size: 11px; }
  .chip .dot { width: 7px; height: 7px; border-radius: 50%; background: currentColor; display: inline-block; }
  .chip-ai { background: var(--md-surface-container-high); color: var(--md-on-surface-variant); }
  .chip-ai.on { background: var(--md-tertiary-container); color: var(--md-on-tertiary-container); }
  .chip-ai.off { background: var(--md-surface-container-high); color: var(--md-on-surface-variant); }
  .chip-qtype { background: var(--md-primary-container); color: var(--md-on-primary-container); }
  .chip-source { background: var(--md-secondary-container); color: var(--md-on-secondary-container); }
  .chip-source.src-ai { background: color-mix(in srgb, var(--md-tertiary-container) 82%, transparent); color: var(--md-on-tertiary-container); }
  .chip-source.src-import { background: var(--md-primary-container); color: var(--md-on-primary-container); }
  .chip-source.src-manual { background: var(--md-secondary-container); color: var(--md-on-secondary-container); }
  .chip-source.src-bank { background: var(--md-surface-container-highest); color: var(--md-on-surface-variant); }
  .chip-flag { background: var(--md-surface-container-high); color: var(--md-on-surface-variant); font-weight: 550; }
  .chip-ok { background: var(--md-tertiary-container); color: var(--md-on-tertiary-container); }
  .chip-error { background: var(--md-error-container); color: var(--md-on-error-container); }

  /* ------------------------------------------------------------ Cards / Forms */
  .md-card {
    background: var(--md-surface-container-low);
    border: 1px solid var(--md-outline-variant);
    border-radius: var(--radius-card);
    padding: 20px 22px;
    box-shadow: var(--md-elevation-1);
    margin-bottom: 18px;
  }
  .card-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin-bottom: 14px; }
  .card-title { font-size: 16px; line-height: 1.35; }
  .hint, .muted { color: var(--md-on-surface-variant); font-size: 12.5px; }
  .hint { line-height: 1.65; }
  .mono { font-family: var(--font-mono); }
  .nowrap { white-space: nowrap; }

  .stat-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 14px; margin-bottom: 18px; }
  .stat-card {
    display: flex; align-items: center; gap: 14px;
    padding: 18px; border-radius: var(--radius-card);
    background: var(--md-surface-container-low); border: 1px solid var(--md-outline-variant);
    box-shadow: var(--md-elevation-1);
  }
  .stat-icon {
    width: 46px; height: 46px; border-radius: 14px; display: grid; place-items: center; flex: none;
    background: var(--md-primary-container); color: var(--md-on-primary-container);
  }
  .stat-icon.tertiary { background: var(--md-tertiary-container); color: var(--md-on-tertiary-container); }
  .stat-icon.secondary { background: var(--md-secondary-container); color: var(--md-on-secondary-container); }
  .stat-label { display: block; color: var(--md-on-surface-variant); font-size: 12px; }
  .stat-card strong { display: block; font-size: 24px; line-height: 1.35; font-weight: 750; letter-spacing: .01em; }
  .stat-hint { display: block; color: var(--md-on-surface-variant); font-size: 11.5px; }

  .kv { margin: 0; }
  .kv > div { display: flex; align-items: flex-start; gap: 14px; padding: 9px 0; border-bottom: 1px dashed var(--md-outline-variant); }
  .kv > div:last-child { border-bottom: 0; }
  .kv dt { width: 138px; flex: none; color: var(--md-on-surface-variant); font-size: 13px; }
  .kv dd { margin: 0; word-break: break-all; font-size: 13px; }

  .field { display: flex; flex-direction: column; gap: 6px; margin-bottom: 14px; }
  .field-label { color: var(--md-on-surface-variant); font-size: 12.5px; font-weight: 550; }
  .field input, .field textarea, .field select,
  .compact-field select, .jump-wrap input {
    width: 100%; padding: 11px 13px; border: 1px solid var(--md-outline);
    border-radius: var(--radius-field); background: var(--md-surface-container-lowest);
    color: var(--md-on-surface); outline: none; transition: border-color .16s ease, box-shadow .16s ease, background-color .16s ease;
  }
  .field textarea { resize: vertical; min-height: 84px; line-height: 1.65; }
  .field input:focus, .field textarea:focus, .field select:focus,
  .compact-field select:focus, .jump-wrap input:focus {
    border-color: var(--md-primary); box-shadow: 0 0 0 3px color-mix(in srgb, var(--md-primary) 18%, transparent);
  }
  .field input::placeholder, .field textarea::placeholder { color: var(--md-on-surface-variant); opacity: .72; }
  .field select, .compact-field select { appearance: none; -webkit-appearance: none; padding-right: 34px; }
  .field select, .compact-field select {
    background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='16' height='16' viewBox='0 0 24 24' fill='none' stroke='%23767680' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M6 9l6 6 6-6'/%3E%3C/svg%3E");
    background-repeat: no-repeat; background-position: right 11px center;
  }
  html[data-theme="dark"] .field select, html[data-theme="dark"] .compact-field select {
    background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='16' height='16' viewBox='0 0 24 24' fill='none' stroke='%2390909a' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M6 9l6 6 6-6'/%3E%3C/svg%3E");
  }
  .form-row { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; margin: 8px 0; }
  .form-row .field { margin-bottom: 0; }
  .field.inline { flex-direction: row; align-items: center; gap: 9px; }
  .field.inline .field-label { flex: none; }
  .field.inline select, .field.inline input { width: auto; min-width: 180px; }
  .form-grid-2 { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
  .form-grid-2 .field { margin-bottom: 0; }
  .form-grid-2 + .field { margin-top: 14px; }
  #a-max { width: 128px; }
  .check-row { display: flex; align-items: center; gap: 9px; flex-wrap: wrap; margin: 14px 0; color: var(--md-on-surface-variant); font-size: 13px; }
  .check-row input[type="checkbox"] { width: 18px; height: 18px; accent-color: var(--md-primary); }
  .field-note { margin-top: 2px; }

  /* ------------------------------------------------------------ Bank toolbar */
  .bank-toolbar-card { padding-bottom: 18px; }
  .bank-head { display: flex; align-items: center; justify-content: space-between; gap: 14px; flex-wrap: wrap; margin-bottom: 16px; }
  .bank-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .toolbar { display: flex; flex-direction: column; gap: 12px; }
  .search-box {
    position: relative; display: flex; align-items: center;
  }
  .search-box > .ico { position: absolute; left: 16px; width: 20px; height: 20px; color: var(--md-on-surface-variant); pointer-events: none; }
  .search-box input {
    width: 100%; height: 48px; padding: 0 48px 0 48px;
    border: 1px solid var(--md-outline); border-radius: var(--radius-pill);
    background: var(--md-surface-container-lowest); color: var(--md-on-surface);
    outline: none; font-size: 14px;
    transition: border-color .16s ease, box-shadow .16s ease, background-color .16s ease;
  }
  .search-box input:focus { border-color: var(--md-primary); box-shadow: 0 0 0 3px color-mix(in srgb, var(--md-primary) 18%, transparent); }
  .search-box input::placeholder { color: var(--md-on-surface-variant); opacity: .8; }
  .search-box input::-webkit-search-cancel-button { display: none; }
  .search-clear {
    position: absolute; right: 7px; width: 36px; height: 36px; border: 0; border-radius: 50%;
    display: grid; place-items: center; background: transparent; color: var(--md-on-surface-variant);
  }
  .search-clear:hover { background: var(--md-surface-container-high); color: var(--md-on-surface); }
  .search-clear[hidden] { display: none; }
  .filter-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .compact-field { display: inline-flex; align-items: center; gap: 7px; color: var(--md-on-surface-variant); font-size: 12.5px; }
  .compact-field select { width: auto; min-width: 112px; padding-top: 8px; padding-bottom: 8px; padding-left: 12px; border-radius: var(--radius-pill); }
  .segmented {
    display: inline-flex; align-items: center; margin-left: auto;
    border: 1px solid var(--md-outline); border-radius: var(--radius-pill);
    overflow: hidden; background: var(--md-surface-container-lowest);
  }
  .seg-btn {
    min-height: 37px; padding: 0 15px; border: 0; border-right: 1px solid var(--md-outline-variant);
    background: transparent; color: var(--md-on-surface-variant); font-size: 12.5px; font-weight: 600;
    transition: background-color .16s ease, color .16s ease;
  }
  .seg-btn:last-child { border-right: 0; }
  .seg-btn:hover { background: var(--md-surface-container-high); color: var(--md-on-surface); }
  .seg-btn.active { background: var(--md-secondary-container); color: var(--md-on-secondary-container); }
  .bank-summary { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin: 16px 2px 10px; }
  .bank-content { min-height: 120px; }
  .bank-content.loading { opacity: .55; pointer-events: none; }

  /* ------------------------------------------------------------ Bank views */
  .empty-state {
    padding: 46px 20px; text-align: center; color: var(--md-on-surface-variant);
    border: 1px dashed var(--md-outline-variant); border-radius: var(--radius-card);
    background: var(--md-surface-container-lowest);
  }
  .empty-state .ico { width: 38px; height: 38px; margin-bottom: 10px; opacity: .65; }
  .empty-state h3 { color: var(--md-on-surface); font-size: 15px; margin-bottom: 4px; }

  .table-wrap { overflow-x: auto; border: 1px solid var(--md-outline-variant); border-radius: var(--radius-card); background: var(--md-surface-container-lowest); }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 11px 12px; border-bottom: 1px solid var(--md-outline-variant); vertical-align: middle; }
  tr:last-child td { border-bottom: 0; }
  th { color: var(--md-on-surface-variant); font-size: 12px; font-weight: 650; white-space: nowrap; background: var(--md-surface-container); position: sticky; top: 0; z-index: 1; }
  tbody tr { transition: background-color .14s ease; }
  tbody tr:hover { background: var(--md-surface-container-low); }
  .col-id { white-space: nowrap; color: var(--md-on-surface-variant); font-variant-numeric: tabular-nums; }
  .col-question { min-width: 260px; max-width: 560px; }
  .col-answer { max-width: 240px; }
  .col-num { white-space: nowrap; font-variant-numeric: tabular-nums; }
  .col-time { white-space: nowrap; font-size: 12px; }
  .col-actions { white-space: nowrap; }
  .answer-inline { font-weight: 650; color: var(--md-primary); word-break: break-word; }
  .q-link {
    display: inline; padding: 0; border: 0; background: transparent; color: var(--md-on-surface);
    font-weight: 600; text-align: left; line-height: 1.55;
  }
  .q-link:hover { color: var(--md-primary); text-decoration: underline; }
  .clamp-2, .clamp-3, .clamp-4 { display: -webkit-box; -webkit-box-orient: vertical; overflow: hidden; }
  .clamp-2 { -webkit-line-clamp: 2; }
  .clamp-3 { -webkit-line-clamp: 3; }
  .clamp-4 { -webkit-line-clamp: 4; }
  .mini-flag {
    display: inline-block; margin-left: 4px; padding: 1px 7px; border-radius: var(--radius-pill);
    background: var(--md-surface-container-high); color: var(--md-on-surface-variant);
    font-size: 10.5px; font-weight: 600; white-space: nowrap;
  }

  .card-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 340px), 1fr)); gap: 14px; }
  .q-card {
    display: flex; flex-direction: column; gap: 12px; padding: 17px 18px;
    border-radius: var(--radius-card); border: 1px solid var(--md-outline-variant);
    background: var(--md-surface-container-low); box-shadow: var(--md-elevation-1);
    cursor: pointer; transition: box-shadow .18s ease, transform .18s ease, border-color .18s ease, background-color .18s ease;
  }
  .q-card:hover { box-shadow: var(--md-elevation-2); transform: translateY(-1px); border-color: color-mix(in srgb, var(--md-primary) 42%, var(--md-outline-variant)); background: var(--md-surface-container); }
  .q-card-top { display: flex; align-items: flex-start; justify-content: space-between; gap: 8px; }
  .chip-row { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
  .q-card-question { font-size: 14.5px; line-height: 1.65; font-weight: 600; color: var(--md-on-surface); display: -webkit-box; -webkit-line-clamp: 4; -webkit-box-orient: vertical; overflow: hidden; white-space: pre-wrap; word-break: break-word; }
  .q-card-options { color: var(--md-on-surface-variant); font-size: 12.5px; line-height: 1.55; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; word-break: break-word; }
  .q-card-answer {
    display: flex; align-items: baseline; gap: 8px; padding: 9px 12px; border-radius: 10px;
    border-left: 4px solid var(--md-primary); background: var(--md-primary-container); color: var(--md-on-primary-container);
    font-weight: 700; word-break: break-word;
  }
  .q-card-answer-label { font-size: 11px; font-weight: 600; opacity: .75; flex: none; }
  .q-card-foot { display: flex; align-items: center; justify-content: space-between; gap: 8px; color: var(--md-on-surface-variant); font-size: 11.5px; margin-top: auto; }

  .compact-list { border: 1px solid var(--md-outline-variant); border-radius: var(--radius-card); overflow: hidden; background: var(--md-surface-container-lowest); }
  .compact-row {
    display: grid; grid-template-columns: 58px 88px minmax(0, 1fr) 160px 74px;
    align-items: center; gap: 10px; min-height: 46px; padding: 7px 14px;
    border-bottom: 1px solid var(--md-outline-variant); cursor: pointer;
    transition: background-color .14s ease;
  }
  .compact-row:last-child { border-bottom: 0; }
  .compact-row:hover { background: var(--md-surface-container); }
  .compact-id { color: var(--md-on-surface-variant); font-size: 12px; font-variant-numeric: tabular-nums; }
  .compact-question { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 13.5px; font-weight: 550; color: var(--md-on-surface); }
  .compact-answer { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 12.5px; font-weight: 650; color: var(--md-primary); }
  .compact-hits { text-align: right; color: var(--md-on-surface-variant); font-size: 11.5px; white-space: nowrap; }

  /* ------------------------------------------------------------ Pager */
  .pager { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin-top: 16px; }
  .pager-info { color: var(--md-on-surface-variant); font-size: 12.5px; }
  .pager-controls { display: flex; align-items: center; gap: 4px; flex-wrap: wrap; }
  .page-indicator { padding: 0 8px; color: var(--md-on-surface-variant); font-size: 12.5px; white-space: nowrap; }
  .jump-wrap { display: inline-flex; align-items: center; gap: 6px; margin-left: 8px; color: var(--md-on-surface-variant); font-size: 12.5px; white-space: nowrap; }
  .jump-wrap input { width: 66px; padding: 7px 8px; text-align: center; border-radius: 10px; }

  /* ------------------------------------------------------------ Search / import / connect */
  .answer-box {
    margin-top: 18px; padding: 18px; border-radius: var(--radius-card);
    background: var(--md-primary-container); color: var(--md-on-primary-container);
    border: 1px solid color-mix(in srgb, var(--md-primary) 28%, transparent);
  }
  .answer-box .head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .answer-box .answer { margin: 12px 0 6px; font-size: 26px; line-height: 1.35; font-weight: 750; word-break: break-word; }
  .answer-box .answer-reason { margin-top: 10px; padding: 10px 12px; border-radius: 10px; background: color-mix(in srgb, var(--md-surface) 55%, transparent); font-size: 13px; line-height: 1.65; white-space: pre-wrap; }
  .answer-box .answer-meta { font-size: 12px; opacity: .82; }
  .saved-banner {
    display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
    margin-top: 12px; padding-top: 12px; border-top: 1px dashed color-mix(in srgb, var(--md-primary) 35%, transparent);
    font-size: 13px; font-weight: 600;
  }
  .saved-banner .saved-icon { width: 24px; height: 24px; border-radius: 50%; display: grid; place-items: center; background: var(--md-tertiary-container); color: var(--md-on-tertiary-container); }
  .saved-banner .saved-icon .ico { width: 15px; height: 15px; }
  .alert { margin-top: 14px; padding: 12px 14px; border-radius: var(--radius-field); font-size: 13px; }
  .alert.warn { background: var(--md-surface-container-high); color: var(--md-on-surface-variant); border: 1px solid var(--md-outline-variant); }
  .alert.err { background: var(--md-error-container); color: var(--md-on-error-container); }
  pre.code {
    margin: 14px 0; padding: 16px; border-radius: var(--radius-field);
    background: var(--md-inverse-surface); color: var(--md-inverse-on-surface);
    overflow: auto; max-height: 460px; font: 12.5px/1.6 var(--font-mono);
  }
  .steps { margin: 12px 0 0; padding-left: 22px; color: var(--md-on-surface-variant); font-size: 13px; line-height: 1.75; }
  .steps li { margin: 5px 0; }
  .steps code, .hint code { font-family: var(--font-mono); font-size: 12px; padding: 1px 5px; border-radius: 6px; background: var(--md-surface-container-high); }

  /* ------------------------------------------------------------ Detail sheet */
  .overlay {
    position: fixed; inset: 0; z-index: 80; display: none;
    align-items: stretch; justify-content: flex-end;
    background: var(--md-scrim); backdrop-filter: blur(3px);
  }
  .overlay.open { display: flex; animation: overlay-in .18s ease; }
  @keyframes overlay-in { from { opacity: 0; } to { opacity: 1; } }
  .sheet {
    width: min(760px, 100vw); height: 100%; display: flex; flex-direction: column;
    background: var(--md-surface-container-low); color: var(--md-on-surface);
    border-radius: var(--radius-dialog) 0 0 var(--radius-dialog);
    box-shadow: var(--md-elevation-4); overflow: hidden;
    animation: sheet-in .24s cubic-bezier(.2, 0, 0, 1);
  }
  @keyframes sheet-in { from { transform: translateX(36px); opacity: .65; } to { transform: translateX(0); opacity: 1; } }
  .sheet-head {
    display: flex; align-items: flex-start; justify-content: space-between; gap: 14px;
    padding: 20px 22px 14px 24px; border-bottom: 1px solid var(--md-outline-variant);
    background: var(--md-surface-container-low);
  }
  .sheet-head h2 { font-size: 19px; line-height: 1.35; }
  .sheet-sub { margin-top: 3px; color: var(--md-on-surface-variant); font-size: 12.5px; }
  .sheet-body { flex: 1; overflow-y: auto; padding: 20px 24px 26px; }
  .sheet-foot {
    display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
    padding: 14px 22px; border-top: 1px solid var(--md-outline-variant);
    background: var(--md-surface-container);
  }
  .sheet-foot-left, .sheet-foot-right { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }

  .detail-loading { display: flex; align-items: center; gap: 10px; color: var(--md-on-surface-variant); padding: 32px 4px; }
  .spinner { width: 20px; height: 20px; border: 2.5px solid var(--md-outline-variant); border-top-color: var(--md-primary); border-radius: 50%; display: inline-block; animation: spin .8s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }
  .detail-chip-line { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; margin-bottom: 14px; }
  .raw-qtype-hint { color: var(--md-on-surface-variant); font-size: 11.5px; }
  .detail-section { margin-top: 18px; }
  .section-title { font-size: 13px; color: var(--md-on-surface-variant); margin-bottom: 8px; letter-spacing: .02em; display: flex; align-items: center; gap: 7px; }
  .section-count { display: inline-grid; place-items: center; min-width: 20px; height: 20px; padding: 0 6px; border-radius: var(--radius-pill); background: var(--md-surface-container-high); font-size: 11px; }
  .detail-question {
    padding: 14px 16px; border-radius: var(--radius-field); border: 1px solid var(--md-outline-variant);
    background: var(--md-surface-container-lowest); font-size: 15.5px; line-height: 1.75;
    white-space: pre-wrap; word-break: break-word;
  }
  .option-list { display: flex; flex-direction: column; gap: 8px; }
  .option-item {
    display: flex; align-items: flex-start; gap: 10px; padding: 10px 13px;
    border-radius: var(--radius-field); border: 1px solid var(--md-outline-variant);
    background: var(--md-surface-container-lowest); font-size: 13.5px; line-height: 1.6;
  }
  .option-letter {
    width: 26px; height: 26px; border-radius: 50%; flex: none; display: grid; place-items: center;
    background: var(--md-surface-container-high); color: var(--md-on-surface-variant);
    font-size: 12px; font-weight: 700;
  }
  .option-text { flex: 1; min-width: 0; white-space: pre-wrap; word-break: break-word; padding-top: 1px; }
  .option-check { color: var(--md-primary); margin-top: 4px; }
  .option-item.correct {
    background: var(--md-primary-container); color: var(--md-on-primary-container);
    border-color: color-mix(in srgb, var(--md-primary) 45%, transparent);
  }
  .option-item.correct .option-letter { background: var(--md-primary); color: var(--md-on-primary); }
  .detail-answer-card {
    padding: 14px 16px; border-radius: var(--radius-field);
    background: var(--md-tertiary-container); color: var(--md-on-tertiary-container);
    border-left: 5px solid var(--md-tertiary);
  }
  .answer-value { font-size: 19px; font-weight: 750; line-height: 1.5; white-space: pre-wrap; word-break: break-word; }
  .image-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(132px, 1fr)); gap: 10px; }
  .image-thumb {
    display: block; aspect-ratio: 4 / 3; border-radius: var(--radius-field); overflow: hidden;
    border: 1px solid var(--md-outline-variant); background: var(--md-surface-container-high);
  }
  .image-thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .reason-box, .note-box {
    padding: 13px 15px; border-radius: var(--radius-field); border: 1px solid var(--md-outline-variant);
    background: var(--md-surface-container-lowest); font-size: 13.5px; line-height: 1.75;
    white-space: pre-wrap; word-break: break-word;
  }
  .note-box { border-left: 4px solid var(--md-secondary); }
  .raw-details { border: 1px solid var(--md-outline-variant); border-radius: var(--radius-field); background: var(--md-surface-container-lowest); overflow: hidden; }
  .raw-details summary { cursor: pointer; padding: 12px 14px; color: var(--md-primary); font-size: 13px; font-weight: 600; user-select: none; }
  .raw-details summary:hover { background: var(--md-surface-container); }
  .raw-pre { margin: 0; padding: 13px 15px; border-top: 1px solid var(--md-outline-variant); background: var(--md-surface-container); white-space: pre-wrap; word-break: break-word; font: 12px/1.65 var(--font-mono); max-height: 320px; overflow: auto; }
  .meta-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 1px; border: 1px solid var(--md-outline-variant); border-radius: var(--radius-field); overflow: hidden; background: var(--md-outline-variant); }
  .meta-item { padding: 10px 13px; background: var(--md-surface-container-lowest); }
  .meta-item .meta-key { display: block; color: var(--md-on-surface-variant); font-size: 11.5px; margin-bottom: 2px; }
  .meta-item .meta-val { font-size: 13px; word-break: break-word; }

  .detail-form .field { margin-bottom: 14px; }
  .form-error { margin-bottom: 14px; padding: 10px 12px; border-radius: var(--radius-field); background: var(--md-error-container); color: var(--md-on-error-container); font-size: 13px; }
  .form-error[hidden] { display: none; }

  /* ------------------------------------------------------------ Toast */
  .toast {
    position: fixed; left: 50%; bottom: 26px; z-index: 120;
    max-width: min(520px, calc(100vw - 32px));
    padding: 11px 18px; border-radius: 12px;
    background: var(--md-inverse-surface); color: var(--md-inverse-on-surface);
    box-shadow: var(--md-elevation-3); font-size: 13px; font-weight: 500;
    opacity: 0; transform: translate(-50%, 16px); pointer-events: none;
    transition: opacity .2s ease, transform .2s ease;
  }
  .toast.show { opacity: 1; transform: translate(-50%, 0); }
  .toast.ok { background: var(--md-tertiary-container); color: var(--md-on-tertiary-container); }
  .toast.err { background: var(--md-error-container); color: var(--md-on-error-container); }
  .toast.warn { background: var(--md-surface-container-highest); color: var(--md-on-surface); }

  .theme-sun { display: none; }
  html[data-theme="dark"] .theme-sun { display: block; }
  html[data-theme="dark"] .theme-moon { display: none; }

  /* ------------------------------------------------------------ Responsive */
  @media (max-width: 1040px) {
    .drawer { display: none; }
    .topbar { margin-left: 0; padding: 12px 16px; }
    main { margin-left: 0; padding: 18px 14px 94px; }
    .bottom-nav {
      display: flex; position: fixed; left: 0; right: 0; bottom: 0; z-index: 40;
      gap: 2px; padding: 6px 8px calc(6px + env(safe-area-inset-bottom, 0px));
      background: var(--md-surface-container); border-top: 1px solid var(--md-outline-variant);
      overflow-x: auto; box-shadow: 0 -2px 10px rgba(0, 0, 0, .08);
    }
    .bottom-nav-item {
      flex: 1 0 76px; min-width: 68px; height: 56px; border: 0; border-radius: 16px;
      display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 3px;
      background: transparent; color: var(--md-on-surface-variant); font-size: 10.5px; font-weight: 550;
    }
    .bottom-nav-item .ico { width: 20px; height: 20px; }
    .bottom-nav-item.active { background: var(--md-secondary-container); color: var(--md-on-secondary-container); font-weight: 650; }
    .segmented { margin-left: 0; }
  }
  @media (max-width: 720px) {
    .topbar { align-items: flex-start; gap: 8px; }
    .topbar-title h1 { font-size: 18px; }
    .page-sub { display: none; }
    .topbar-actions { gap: 2px; }
    .topbar-actions .icon-btn { width: 38px; height: 38px; }
    #ai-pill { max-width: 170px; overflow: hidden; text-overflow: ellipsis; }
    .md-card { padding: 16px; border-radius: 14px; }
    .form-grid-2, .meta-grid { grid-template-columns: 1fr; }
    .bank-actions { width: 100%; }
    .bank-actions .btn { flex: 1 1 auto; }
    .compact-row { grid-template-columns: 46px 84px minmax(0, 1fr) 64px; }
    .compact-answer { display: none; }
    .sheet { width: 100vw; border-radius: 0; }
    .sheet-head { padding: 16px 16px 12px 18px; }
    .sheet-body { padding: 16px 18px 22px; }
    .sheet-foot { padding: 12px 16px; }
    .pager-controls { width: 100%; gap: 2px; }
    .jump-wrap { margin-left: 0; }
    .option-item { padding: 9px 11px; }
  }
  @media (max-width: 460px) {
    .field.inline { flex-direction: column; align-items: stretch; }
    .field.inline select, .field.inline input { width: 100%; }
    .seg-btn { padding: 0 11px; }
    .compact-field { flex: 1 1 calc(50% - 6px); }
    .compact-field select { width: 100%; min-width: 0; }
    .compact-row { grid-template-columns: 42px 78px minmax(0, 1fr); }
    .compact-hits { display: none; }
  }
</style>
</head>
<body>

<svg xmlns="http://www.w3.org/2000/svg" style="display:none" aria-hidden="true">
  <symbol id="ic-dashboard" viewBox="0 0 24 24"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/></symbol>
  <symbol id="ic-search" viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/></symbol>
  <symbol id="ic-upload" viewBox="0 0 24 24"><path d="M12 16V4"/><path d="M7 9l5-5 5 5"/><path d="M4 16v3a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-3"/></symbol>
  <symbol id="ic-database" viewBox="0 0 24 24"><ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v6c0 1.7 3.6 3 8 3s8-1.3 8-3V5"/><path d="M4 11v6c0 1.7 3.6 3 8 3s8-1.3 8-3v-6"/></symbol>
  <symbol id="ic-logs" viewBox="0 0 24 24"><path d="M8 6h12"/><path d="M8 12h12"/><path d="M8 18h12"/><circle cx="4" cy="6" r="1"/><circle cx="4" cy="12" r="1"/><circle cx="4" cy="18" r="1"/></symbol>
  <symbol id="ic-settings" viewBox="0 0 24 24"><path d="M4 6h10"/><path d="M18 6h2"/><circle cx="16" cy="6" r="2"/><path d="M4 12h2"/><path d="M10 12h10"/><circle cx="8" cy="12" r="2"/><path d="M4 18h10"/><path d="M18 18h2"/><circle cx="16" cy="18" r="2"/></symbol>
  <symbol id="ic-plug" viewBox="0 0 24 24"><path d="M9 3v5"/><path d="M15 3v5"/><path d="M7 8h10v3a5 5 0 0 1-10 0z"/><path d="M12 16v5"/></symbol>
  <symbol id="ic-sun" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="M4.93 4.93l1.41 1.41"/><path d="M17.66 17.66l1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="M4.93 19.07l1.41-1.41"/><path d="M17.66 6.34l1.41-1.41"/></symbol>
  <symbol id="ic-moon" viewBox="0 0 24 24"><path d="M20 14.5A8 8 0 1 1 9.5 4a6.5 6.5 0 0 0 10.5 10.5z"/></symbol>
  <symbol id="ic-key" viewBox="0 0 24 24"><circle cx="8" cy="15" r="3"/><path d="M10.5 12.5L20 3"/><path d="M16 7l3 3"/><path d="M13 10l2 2"/></symbol>
  <symbol id="ic-refresh" viewBox="0 0 24 24"><path d="M20 11a8 8 0 0 0-14.1-4.9L4 8"/><path d="M4 4v4h4"/><path d="M4 13a8 8 0 0 0 14.1 4.9L20 16"/><path d="M20 20v-4h-4"/></symbol>
  <symbol id="ic-plus" viewBox="0 0 24 24"><path d="M12 5v14"/><path d="M5 12h14"/></symbol>
  <symbol id="ic-download" viewBox="0 0 24 24"><path d="M12 4v12"/><path d="M7 11l5 5 5-5"/><path d="M4 20h16"/></symbol>
  <symbol id="ic-trash" viewBox="0 0 24 24"><path d="M4 7h16"/><path d="M9 7V4h6v3"/><path d="M6 7l1 13h10l1-13"/><path d="M10 11v6"/><path d="M14 11v6"/></symbol>
  <symbol id="ic-edit" viewBox="0 0 24 24"><path d="M4 20h4L19 9l-4-4L4 16z"/><path d="M14 6l4 4"/></symbol>
  <symbol id="ic-copy" viewBox="0 0 24 24"><rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/></symbol>
  <symbol id="ic-close" viewBox="0 0 24 24"><path d="M6 6l12 12"/><path d="M18 6L6 18"/></symbol>
  <symbol id="ic-chevron-left" viewBox="0 0 24 24"><path d="M15 5l-7 7 7 7"/></symbol>
  <symbol id="ic-chevron-right" viewBox="0 0 24 24"><path d="M9 5l7 7-7 7"/></symbol>
  <symbol id="ic-check" viewBox="0 0 24 24"><path d="M5 12l5 5L20 7"/></symbol>
  <symbol id="ic-image" viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="8.5" cy="9.5" r="1.5"/><path d="M21 15l-5-5L5 20"/></symbol>
  <symbol id="ic-ai" viewBox="0 0 24 24"><path d="M12 3l1.8 4.7L18.5 9.5l-4.7 1.8L12 16l-1.8-4.7L5.5 9.5l4.7-1.8z"/><path d="M19 15l.9 2.1L22 18l-2.1.9L19 21l-.9-2.1L16 18l2.1-.9z"/></symbol>
  <symbol id="ic-info" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 11v5"/><path d="M12 8h.01"/></symbol>
</svg>

<aside class="drawer" aria-label="主导航">
  <div class="brand">
    <span class="brand-logo"><svg class="ico"><use href="#ic-database"></use></svg></span>
    <div>
      <div class="brand-title">OCS AI 题库</div>
      <div class="brand-sub">本地优先 · AI 兜底 · 离线可用</div>
    </div>
  </div>
  <nav class="nav-list">
    <button class="nav-item active" data-tab="dash" type="button"><svg class="ico"><use href="#ic-dashboard"></use></svg><span>概览</span></button>
    <button class="nav-item" data-tab="search" type="button"><svg class="ico"><use href="#ic-search"></use></svg><span>搜题测试</span></button>
    <button class="nav-item" data-tab="import" type="button"><svg class="ico"><use href="#ic-upload"></use></svg><span>导入题库</span></button>
    <button class="nav-item" data-tab="bank" type="button"><svg class="ico"><use href="#ic-database"></use></svg><span>题库管理</span></button>
    <button class="nav-item" data-tab="logs" type="button"><svg class="ico"><use href="#ic-logs"></use></svg><span>调用日志</span></button>
    <button class="nav-item" data-tab="ai" type="button"><svg class="ico"><use href="#ic-settings"></use></svg><span>AI 设置</span></button>
    <button class="nav-item" data-tab="connect" type="button"><svg class="ico"><use href="#ic-plug"></use></svg><span>接入 OCS</span></button>
  </nav>
  <div class="drawer-foot">纯原生 HTML / CSS / JS<br>Material Design 3 · 无外部依赖</div>
</aside>

<header class="topbar">
  <div class="topbar-title">
    <h1 id="page-title">概览</h1>
    <p class="page-sub" id="page-subtitle">题库与 AI 运行状态</p>
  </div>
  <div class="topbar-actions">
    <span class="chip chip-ai" id="ai-pill"><span class="dot"></span>检测中…</span>
    <button class="icon-btn" id="theme-btn" type="button" title="切换主题" aria-label="切换主题">
      <svg class="ico theme-moon"><use href="#ic-moon"></use></svg>
      <svg class="ico theme-sun"><use href="#ic-sun"></use></svg>
    </button>
    <button class="icon-btn" id="token-btn" type="button" title="令牌设置" aria-label="令牌设置">
      <svg class="ico"><use href="#ic-key"></use></svg>
    </button>
    <button class="icon-btn" id="refresh-btn" type="button" title="刷新当前页面" aria-label="刷新当前页面">
      <svg class="ico"><use href="#ic-refresh"></use></svg>
    </button>
  </div>
</header>

<nav class="bottom-nav" aria-label="移动端导航">
  <button class="bottom-nav-item active" data-tab="dash" type="button"><svg class="ico"><use href="#ic-dashboard"></use></svg><span>概览</span></button>
  <button class="bottom-nav-item" data-tab="search" type="button"><svg class="ico"><use href="#ic-search"></use></svg><span>搜题</span></button>
  <button class="bottom-nav-item" data-tab="import" type="button"><svg class="ico"><use href="#ic-upload"></use></svg><span>导入</span></button>
  <button class="bottom-nav-item" data-tab="bank" type="button"><svg class="ico"><use href="#ic-database"></use></svg><span>题库</span></button>
  <button class="bottom-nav-item" data-tab="logs" type="button"><svg class="ico"><use href="#ic-logs"></use></svg><span>日志</span></button>
  <button class="bottom-nav-item" data-tab="ai" type="button"><svg class="ico"><use href="#ic-settings"></use></svg><span>AI</span></button>
  <button class="bottom-nav-item" data-tab="connect" type="button"><svg class="ico"><use href="#ic-plug"></use></svg><span>接入</span></button>
</nav>

<main>
  <section class="panel active" id="panel-dash">
    <div class="stat-grid" id="cards"></div>
    <div class="md-card">
      <div class="card-head">
        <h2 class="card-title">运行状态</h2>
        <button class="btn tonal" id="ping-btn" type="button"><svg class="ico"><use href="#ic-ai"></use></svg>测试 AI 连通性</button>
      </div>
      <dl class="kv" id="status"></dl>
      <div class="form-row">
        <span class="hint" id="ping-info">会真实发一次请求，消耗少量 token</span>
      </div>
      <p class="hint field-note">AI 未启用或要换 Key？到「AI 设置」里填写，保存后立即生效，不用重启服务。</p>
    </div>
  </section>

  <section class="panel" id="panel-search">
    <div class="md-card">
      <div class="card-head">
        <div>
          <h2 class="card-title">搜题测试</h2>
          <p class="hint">与 OCS 走的是同一条链路：先查本地题库，未命中再问 AI；AI 自动入库的题目会完整记录题干、选项、解析与原始输出。</p>
        </div>
      </div>
      <label class="field">
        <span class="field-label">题目</span>
        <input id="s-title" placeholder="粘贴题干，例如：1+2 等于几？（ ）">
      </label>
      <label class="field">
        <span class="field-label">选项（可留空）</span>
        <textarea id="s-options" rows="4" placeholder="A. 1&#10;B. 2&#10;C. 3&#10;D. 4"></textarea>
      </label>
      <div class="form-row">
        <label class="field inline">
          <span class="field-label">题型</span>
          <select id="s-type">
            <option value="">自动判断</option>
            <option value="single">单选题</option>
            <option value="multiple">多选题</option>
            <option value="judgement">判断题</option>
            <option value="completion">填空题</option>
            <option value="essay">简答题</option>
          </select>
        </label>
        <button class="btn filled" id="s-btn" type="button"><svg class="ico"><use href="#ic-search"></use></svg>搜索</button>
        <span class="hint">题型在界面统一显示中文，内部匹配与 OCS 协议仍保留英文规范值</span>
      </div>
      <div id="s-result"></div>
    </div>
  </section>

  <section class="panel" id="panel-import">
    <div class="md-card">
      <div class="card-head"><h2 class="card-title">导入题库</h2></div>
      <p class="hint">
        支持三种格式：① 每行 <code>题目----答案</code>；② JSON 数组
        <code>[{"question":"题目","answer":"A","options":"A. 1\nB. 2","type":"单选题"}]</code>；
        ③ JSON 二维数组 <code>[["题目","答案"]]</code>。重复题目会按归一化题干覆盖更新。
      </p>
      <label class="field" style="margin-top:14px">
        <span class="field-label">题库内容</span>
        <textarea id="i-text" rows="14" placeholder="1+2 等于几？----B&#10;中华人民共和国的首都是？----北京&#10;水在标准大气压下的沸点是多少？----100℃"></textarea>
      </label>
      <div class="form-row">
        <button class="btn filled" id="i-btn" type="button"><svg class="ico"><use href="#ic-upload"></use></svg>开始导入</button>
        <span class="muted" id="i-info"></span>
      </div>
    </div>
  </section>

  <section class="panel" id="panel-bank">
    <div class="md-card bank-toolbar-card">
      <div class="bank-head">
        <div>
          <h2 class="card-title">本地题库</h2>
          <p class="hint">支持全文搜索、题型/来源筛选、排序、三种视图与分页浏览</p>
        </div>
        <div class="bank-actions">
          <button class="btn filled" id="b-add" type="button"><svg class="ico"><use href="#ic-plus"></use></svg>新增题目</button>
          <button class="btn outlined" id="b-export" type="button"><svg class="ico"><use href="#ic-download"></use></svg>导出 JSON</button>
          <button class="btn danger-tonal" id="b-purge" type="button"><svg class="ico"><use href="#ic-trash"></use></svg>清空 AI 缓存</button>
        </div>
      </div>
      <div class="toolbar">
        <div class="search-box">
          <svg class="ico"><use href="#ic-search"></use></svg>
          <input id="b-key" type="search" placeholder="搜索题干、选项、答案、解析或备注…" autocomplete="off" spellcheck="false" aria-label="搜索题库">
          <button class="search-clear" id="b-clear" type="button" title="清空搜索" aria-label="清空搜索" hidden><svg class="ico sm"><use href="#ic-close"></use></svg></button>
        </div>
        <div class="filter-row">
          <label class="compact-field">题型
            <select id="b-qtype">
              <option value="">全部题型</option>
              <option value="single">单选题</option>
              <option value="multiple">多选题</option>
              <option value="judgement">判断题</option>
              <option value="completion">填空题</option>
              <option value="essay">简答题</option>
              <option value="empty">未分类</option>
            </select>
          </label>
          <label class="compact-field">来源
            <select id="b-source">
              <option value="">全部来源</option>
              <option value="ai">AI</option>
              <option value="import">导入</option>
              <option value="manual">人工</option>
            </select>
          </label>
          <label class="compact-field">排序
            <select id="b-sort">
              <option value="updated_desc">最近更新</option>
              <option value="created_desc">最新创建</option>
              <option value="hits_desc">命中最多</option>
              <option value="id_desc">ID 倒序</option>
              <option value="id_asc">ID 正序</option>
            </select>
          </label>
          <label class="compact-field">每页
            <select id="b-page-size">
              <option value="20">20</option>
              <option value="50" selected>50</option>
              <option value="100">100</option>
              <option value="200">200</option>
            </select>
          </label>
          <div class="segmented" role="group" aria-label="题库显示样式">
            <button class="seg-btn active" type="button" data-view="table" aria-pressed="true">表格</button>
            <button class="seg-btn" type="button" data-view="cards" aria-pressed="false">卡片</button>
            <button class="seg-btn" type="button" data-view="compact" aria-pressed="false">紧凑</button>
          </div>
        </div>
      </div>
      <div class="bank-summary">
        <span class="muted" id="b-info">加载中…</span>
        <span class="hint">点击题目可查看完整详情、AI 解析与原始输出</span>
      </div>
      <div id="b-content" class="bank-content"></div>
      <div class="pager">
        <div class="pager-info" id="b-range">第 0–0 条，共 0 条</div>
        <div class="pager-controls">
          <button class="btn ghost small" id="b-first" type="button">首页</button>
          <button class="btn ghost small" id="b-prev" type="button">上一页</button>
          <span class="page-indicator" id="b-page">第 1 / 1 页</span>
          <button class="btn ghost small" id="b-next" type="button">下一页</button>
          <button class="btn ghost small" id="b-last" type="button">末页</button>
          <span class="jump-wrap">跳至 <input id="b-jump" type="number" min="1" value="1" aria-label="跳转页码"> 页
            <button class="btn tonal small" id="b-jump-btn" type="button">跳转</button>
          </span>
        </div>
      </div>
    </div>
  </section>

  <section class="panel" id="panel-logs">
    <div class="md-card">
      <div class="card-head">
        <div>
          <h2 class="card-title">调用日志</h2>
          <p class="hint">只保留最近 100 条，日志用于排查「为什么没答上」</p>
        </div>
        <div class="bank-actions">
          <button class="btn outlined" id="l-refresh" type="button"><svg class="ico"><use href="#ic-refresh"></use></svg>刷新</button>
          <button class="btn danger-tonal" id="l-clear" type="button"><svg class="ico"><use href="#ic-trash"></use></svg>清空日志</button>
        </div>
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
    <div class="md-card">
      <div class="card-head"><h2 class="card-title">AI 设置</h2></div>
      <p class="hint">
        保存后立即生效，并写回项目根目录的 <code>.env</code>，重启后依然有效。
        也可以直接编辑 <code>.env</code>，回到这里点「重新读取 .env」，不用重启服务。
      </p>
      <div style="height:14px"></div>
      <label class="field">
        <span class="field-label">接口地址（AI_BASE_URL）</span>
        <input id="a-base" placeholder="https://api.deepseek.com">
      </label>
      <label class="field">
        <span class="field-label">API Key（已保存时留空表示不修改）</span>
        <input id="a-key" type="password" autocomplete="new-password" placeholder="sk-...">
      </label>
      <label class="field">
        <span class="field-label">模型（AI_MODEL）</span>
        <input id="a-model" placeholder="deepseek-chat">
      </label>
      <div class="form-row">
        <label class="field inline">
          <span class="field-label">思考模式</span>
          <select id="a-thinking">
            <option value="auto">跟随接口默认</option>
            <option value="off">关闭（最省）</option>
            <option value="low">低</option>
            <option value="medium">中</option>
            <option value="high">高</option>
          </select>
        </label>
        <label class="field inline">
          <span class="field-label">最大输出 tokens</span>
          <input id="a-max" type="number" min="64" max="8192" step="64">
        </label>
      </div>
      <p class="hint field-note">
        关闭思考对 Qwen3（百炼）、OpenRouter、GPT-5 等有效；DeepSeek 的 deepseek-chat 本身不思考，deepseek-reasoner 无法关闭。
        接口不认识这些参数时会自动退回默认，不影响答题。
      </p>
      <div class="check-row">
        <input type="checkbox" id="a-vision">
        <label for="a-vision">图片题把 base64 交给视觉模型</label>
        <span class="muted" id="a-key-state"></span>
      </div>
      <div class="form-row">
        <button class="btn filled" id="a-save" type="button"><svg class="ico"><use href="#ic-check"></use></svg>保存并生效</button>
        <button class="btn outlined" id="a-reload" type="button"><svg class="ico"><use href="#ic-refresh"></use></svg>重新读取 .env</button>
        <button class="btn tonal" id="a-ping" type="button"><svg class="ico"><use href="#ic-ai"></use></svg>测试连通性</button>
        <span class="hint" id="a-info"></span>
      </div>
    </div>
  </section>

  <section class="panel" id="panel-connect">
    <div class="md-card">
      <div class="card-head"><h2 class="card-title">接入 OCS 网课助手</h2></div>
      <ol class="steps">
        <li>OCS 悬浮窗 → <b>通用</b> → <b>⚙️ 全局设置</b> → <b>题库配置</b>。</li>
        <li>把下面整段 JSON 粘贴进去 → 点「应用」→ 弹窗提示成功后刷新网课页面。</li>
        <li>用 <b>通用 → 🌐 在线搜题</b> 试一道题，结果带「AI」标签说明走的是 AI，秒回说明命中本地题库。</li>
        <li>默认用 <code>GM_xmlhttpRequest</code>，OCS 5.4 已内置 <code>127.0.0.1 / localhost</code> 白名单；若改成局域网 IP，需要在脚本头部加 <code>@connect 你的IP</code>，或安装「全域名通用版本」。</li>
      </ol>
      <pre class="code" id="c-code">加载中…</pre>
      <div class="form-row">
        <button class="btn filled" id="c-copy" type="button"><svg class="ico"><use href="#ic-copy"></use></svg>复制配置</button>
        <button class="btn outlined" id="c-refresh" type="button"><svg class="ico"><use href="#ic-refresh"></use></svg>重新生成</button>
        <span class="hint" id="c-info"></span>
      </div>
    </div>
  </section>
</main>

<div class="overlay" id="detail-overlay" aria-hidden="true">
  <section class="sheet" role="dialog" aria-modal="true" aria-labelledby="d-title">
    <header class="sheet-head">
      <div>
        <h2 id="d-title">题目详情</h2>
        <div class="sheet-sub" id="d-subtitle"></div>
      </div>
      <button class="icon-btn" data-action="close" type="button" title="关闭" aria-label="关闭">
        <svg class="ico"><use href="#ic-close"></use></svg>
      </button>
    </header>
    <div class="sheet-body" id="detail-content"></div>
    <footer class="sheet-foot" id="detail-footer"></footer>
  </section>
</div>

<div id="toast" class="toast" role="status" aria-live="polite"></div>

<script>
(function () {
  'use strict';

  var TOKEN_KEY = 'ocs_bank_token';
  var THEME_KEY = 'ocs_bank_theme';
  var VIEW_KEY = 'ocs_bank_view';
  var PAGE_SIZE_KEY = 'ocs_bank_page_size';
  var PAGE_SIZES = [20, 50, 100, 200];

  var QTYPE_LABELS = {
    single: '单选题',
    multiple: '多选题',
    judgement: '判断题',
    completion: '填空题',
    essay: '简答题'
  };
  var QTYPE_ALIASES = {
    single: 'single', radio: 'single', '单选': 'single', '单选题': 'single', '单项选择': 'single', '1': 'single',
    multiple: 'multiple', checkbox: 'multiple', multi: 'multiple', '多选': 'multiple', '多选题': 'multiple', '多项选择': 'multiple', '2': 'multiple',
    judgement: 'judgement', judge: 'judgement', tf: 'judgement', truefalse: 'judgement', '判断': 'judgement', '判断题': 'judgement', '3': 'judgement',
    completion: 'completion', fill: 'completion', blank: 'completion', '填空': 'completion', '填空题': 'completion', '4': 'completion',
    essay: 'essay', shortanswer: 'essay', '简答': 'essay', '简答题': 'essay', '问答题': 'essay'
  };
  var SOURCE_LABELS = { ai: 'AI', import: '导入', manual: '人工', bank: '本地题库' };
  var TRUE_WORDS = ['对', '正确', '是', '√', 't', 'true', 'yes', 'y', '1'];
  var FALSE_WORDS = ['错', '错误', '否', '×', 'x', 'f', 'false', 'no', 'n', '0'];
  var PAGE_META = {
    dash: { title: '概览', sub: '题库与 AI 运行状态' },
    search: { title: '搜题测试', sub: '与 OCS 共用同一条检索链路' },
    import: { title: '导入题库', sub: '批量导入本地题目' },
    bank: { title: '题库管理', sub: '搜索、筛选、排序与维护本地题目' },
    logs: { title: '调用日志', sub: '最近 100 条检索记录' },
    ai: { title: 'AI 设置', sub: '模型与接口配置' },
    connect: { title: '接入 OCS', sub: '复制 OCS 题库配置' }
  };

  var state = {
    tab: 'dash',
    page: 1,
    pageSize: readPageSize(),
    view: readView(),
    keyword: '',
    qtype: '',
    source: '',
    sort: 'updated_desc',
    items: [],
    total: 0,
    pages: 1,
    searchTimer: null,
    detailId: null,
    detail: null,
    detailMode: 'view',
    detailIndex: -1,
    configText: ''
  };

  function el(id) { return document.getElementById(id); }

  function storageGet(key) {
    try { return localStorage.getItem(key) || ''; } catch (err) { return ''; }
  }
  function storageSet(key, value) {
    try { localStorage.setItem(key, value); } catch (err) { /* ignore */ }
  }
  function readPageSize() {
    var n = parseInt(storageGet(PAGE_SIZE_KEY), 10);
    return PAGE_SIZES.indexOf(n) >= 0 ? n : 50;
  }
  function readView() {
    var v = storageGet(VIEW_KEY);
    return ['table', 'cards', 'compact'].indexOf(v) >= 0 ? v : 'table';
  }
  function token() { return storageGet(TOKEN_KEY); }

  function normalizeQtypeKey(value) {
    var s = String(value === null || value === undefined ? '' : value).trim().toLowerCase();
    if (!s) return '';
    if (QTYPE_LABELS[s]) return s;
    if (QTYPE_ALIASES[s]) return QTYPE_ALIASES[s];
    var keys = Object.keys(QTYPE_ALIASES);
    for (var i = 0; i < keys.length; i++) {
      var key = keys[i];
      if (key.length >= 2 && s.indexOf(key) !== -1) return QTYPE_ALIASES[key];
    }
    return s;
  }

  function qtypeLabel(value) {
    var key = normalizeQtypeKey(value);
    return QTYPE_LABELS[key] || '未分类';
  }

  function rawQtypeLabel(value) {
    var s = String(value === null || value === undefined ? '' : value).trim();
    if (!s) return '';
    var key = normalizeQtypeKey(s);
    if (QTYPE_LABELS[key]) return QTYPE_LABELS[key];
    return s;
  }

  function sourceLabel(value) {
    var s = String(value === null || value === undefined ? '' : value).trim().toLowerCase();
    if (!s) return '未标注';
    return SOURCE_LABELS[s] || s;
  }

  function sourceClass(value) {
    var s = String(value || '').trim().toLowerCase();
    if (s === 'ai') return 'src-ai';
    if (s === 'import') return 'src-import';
    if (s === 'manual') return 'src-manual';
    if (s === 'bank') return 'src-bank';
    return '';
  }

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

  function formatTime(value) {
    var s = String(value || '');
    if (!s) return '-';
    return s.replace('T', ' ').slice(0, 16);
  }

  var toastTimer = null;
  function toast(message, kind) {
    var box = el('toast');
    box.textContent = message;
    box.className = 'toast show ' + (kind || '');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { box.className = 'toast'; }, 3000);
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
      if (input === null) throw new Error('需要访问令牌');
      storageSet(TOKEN_KEY, input.trim());
      return api(path, options, true);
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

  async function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      try {
        await navigator.clipboard.writeText(text);
        return;
      } catch (err) { /* fallback below */ }
    }
    var area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    area.style.position = 'fixed';
    area.style.left = '-9999px';
    document.body.appendChild(area);
    area.select();
    var ok = false;
    try { ok = document.execCommand('copy'); } catch (err) { ok = false; }
    document.body.removeChild(area);
    if (!ok) throw new Error('复制失败，请手动选中复制');
  }

  // ---------------------------------------------------------------- 主题

  function currentTheme() {
    return document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
  }

  function applyTheme(theme, persist) {
    var t = theme === 'dark' ? 'dark' : 'light';
    document.documentElement.setAttribute('data-theme', t);
    if (persist) storageSet(THEME_KEY, t);
    var btn = el('theme-btn');
    if (btn) btn.title = t === 'dark' ? '切换到明亮主题' : '切换到深色主题';
  }

  function initTheme() {
    var stored = storageGet(THEME_KEY);
    var initial = stored === 'dark' || stored === 'light'
      ? stored
      : (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
    applyTheme(initial, false);
    if (window.matchMedia) {
      var mq = window.matchMedia('(prefers-color-scheme: dark)');
      var handler = function (event) {
        if (!storageGet(THEME_KEY)) applyTheme(event.matches ? 'dark' : 'light', false);
      };
      if (mq.addEventListener) mq.addEventListener('change', handler);
      else if (mq.addListener) mq.addListener(handler);
    }
  }

  function toggleTheme() {
    applyTheme(currentTheme() === 'dark' ? 'light' : 'dark', true);
  }

  // ---------------------------------------------------------------- 概览

  async function loadDash() {
    var data = await api('/api/stats');
    var today = data.today || {};
    var aiCount = (data.sources && data.sources.ai) || 0;

    var cards = [
      { label: '题库总量', value: data.bank_size || 0, hint: '条题目', icon: 'ic-database', tone: '' },
      { label: 'AI 生成', value: aiCount, hint: '条已入库', icon: 'ic-ai', tone: 'tertiary' },
      { label: '今日请求', value: today.queries || 0, hint: '次', icon: 'ic-search', tone: 'secondary' },
      { label: '今日命中', value: today.hits || 0, hint: '次', icon: 'ic-check', tone: '' },
      { label: '题库命中率', value: pct(today.bank_hits, today.queries), hint: '不含 AI 兜底', icon: 'ic-database', tone: 'secondary' },
      { label: 'AI 作答', value: today.ai_answers || 0, hint: '次', icon: 'ic-ai', tone: 'tertiary' }
    ];

    el('cards').innerHTML = cards.map(function (item) {
      return '<div class="stat-card">' +
        '<span class="stat-icon ' + item.tone + '"><svg class="ico"><use href="#' + item.icon + '"></use></svg></span>' +
        '<div><span class="stat-label">' + escapeHtml(item.label) + '</span>' +
        '<strong>' + escapeHtml(item.value) + '</strong>' +
        '<span class="stat-hint">' + escapeHtml(item.hint) + '</span></div></div>';
    }).join('');

    var ai = data.ai || {};
    var pill = el('ai-pill');
    if (ai.enabled) {
      pill.className = 'chip chip-ai on';
      pill.innerHTML = '<span class="dot"></span>AI 已启用 · ' + escapeHtml(ai.model || '');
    } else {
      pill.className = 'chip chip-ai off';
      pill.innerHTML = '<span class="dot"></span>AI 未启用';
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
      '<span class="chip ' + (isAI ? 'chip-ok' : 'chip-qtype') + '">' + escapeHtml(isAI ? 'AI 作答' : '本地题库') + '</span>' +
      '<span class="chip chip-qtype">' + escapeHtml(qtypeLabel(data.qtype)) + '</span>' +
      '<span class="chip chip-flag">' + escapeHtml(sourceLabel(data.source)) + '</span>' +
      '<span class="answer-meta">匹配度 ' + (Number(data.score || 0) * 100).toFixed(1) + '% · 置信度 ' +
      (Number(data.confidence || 0) * 100).toFixed(0) + '% · ' + Number(data.latency_ms || 0) + ' ms</span>' +
      '</div>' +
      '<div class="answer">' + escapeHtml(data.answer) + '</div>';

    if (isAI && data.ai_reason) {
      html += '<div class="answer-reason"><b>AI 解析：</b>' + escapeHtml(data.ai_reason) + '</div>';
    }
    if (data.saved_id) {
      html += '<div class="saved-banner">' +
        '<span class="saved-icon"><svg class="ico"><use href="#ic-check"></use></svg></span>' +
        '<span>已存入题库</span>' +
        '<button class="btn tonal small" type="button" data-open-qid="' + escapeHtml(data.saved_id) + '">查看详情</button>' +
        '</div>';
    }
    html += '</div>';

    var rows = (data.candidates || []).map(function (item) {
      return '<tr><td class="col-question"><div class="clamp-2">' + escapeHtml(item.question) + '</div></td>' +
        '<td><span class="chip chip-qtype sm">' + escapeHtml(qtypeLabel(item.type || data.qtype)) + '</span></td>' +
        '<td><b>' + escapeHtml(item.answer) + '</b></td>' +
        '<td><span class="chip chip-source sm ' + sourceClass(item.source) + '">' + escapeHtml(sourceLabel(item.source)) + '</span></td>' +
        '<td>' + Number(item.score || 0).toFixed(3) + '</td></tr>';
    }).join('');

    if (rows) {
      html += '<div class="table-wrap" style="margin-top:16px"><table><thead><tr><th>候选题目</th><th>题型</th><th>答案</th><th>来源</th><th>分数</th></tr></thead><tbody>' + rows + '</tbody></table></div>';
    }

    if (data.ai_raw) {
      html += '<details class="raw-details" style="margin-top:14px"><summary>查看 AI 原始输出</summary><pre class="raw-pre">' + escapeHtml(data.ai_raw) + '</pre></details>';
    }

    box.innerHTML = html;
  }

  async function doSearch() {
    var title = el('s-title').value.trim();
    if (!title) { toast('先填题目', 'warn'); return; }
    var btn = el('s-btn');
    btn.disabled = true;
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
      btn.disabled = false;
    }
  }

  // ---------------------------------------------------------------- 导入

  async function doImport() {
    var text = el('i-text').value;
    if (!text.trim()) { toast('先粘贴题库内容', 'warn'); return; }
    var btn = el('i-btn');
    btn.disabled = true;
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
      btn.disabled = false;
    }
  }

  // ---------------------------------------------------------------- 题库

  function splitOptionLines(value) {
    if (Array.isArray(value)) {
      return value.map(function (item) { return String(item || '').trim(); }).filter(Boolean);
    }
    var text = String(value === null || value === undefined ? '' : value).trim();
    if (!text) return [];
    if (text.charAt(0) === '[') {
      try {
        var parsed = JSON.parse(text);
        if (Array.isArray(parsed)) {
          return parsed.map(function (item) { return String(item || '').trim(); }).filter(Boolean);
        }
      } catch (err) { /* treat as plain text */ }
    }
    return text.split(/\r?\n/).map(function (line) { return line.trim(); }).filter(Boolean);
  }

  function cleanOptionText(option) {
    return String(option === null || option === undefined ? '' : option)
      .replace(/^\s*[A-Ha-h]\s*[.、．)）:：]\s*/, '')
      .trim();
  }

  function normalizeForCompare(value) {
    return String(value === null || value === undefined ? '' : value)
      .toLowerCase()
      .replace(/[\s\u3000,，、;；.。:：!！?？"'“”‘’()（）\[\]【】#]+/g, '');
  }

  function parseAnswerLetters(answer, qtype, optionCount) {
    var raw = String(answer || '').trim();
    if (!raw) return [];
    var choiceType = !qtype || qtype === 'single' || qtype === 'multiple';
    if (!choiceType) return [];
    var letters = raw.replace(/[\s,，、;；\/&和及#]+/g, '').toUpperCase();
    if (!/^[A-H]{1,8}$/.test(letters)) return [];
    if (optionCount) {
      var allValid = letters.split('').every(function (ch) {
        return ch.charCodeAt(0) - 65 < optionCount;
      });
      return allValid ? letters.split('') : [];
    }
    return letters.split('');
  }

  function isCorrectOption(optionText, index, answer, qtype, optionCount) {
    var letter = String.fromCharCode(65 + index);
    var letters = parseAnswerLetters(answer, qtype, optionCount);
    if (letters.indexOf(letter) !== -1) return true;
    var ans = normalizeForCompare(answer);
    var opt = normalizeForCompare(cleanOptionText(optionText));
    if (!ans || !opt) return false;
    if (ans === opt) return true;
    if (TRUE_WORDS.indexOf(ans) !== -1 && TRUE_WORDS.indexOf(opt) !== -1) return true;
    if (FALSE_WORDS.indexOf(ans) !== -1 && FALSE_WORDS.indexOf(opt) !== -1) return true;
    return false;
  }

  function emptyState() {
    return '<div class="empty-state">' +
      '<svg class="ico"><use href="#ic-search"></use></svg>' +
      '<h3>没有找到题目</h3>' +
      '<p class="muted">试试调整关键词、题型或来源筛选</p>' +
      '</div>';
  }

  function renderTable(items) {
    if (!items.length) return emptyState();
    var rows = items.map(function (item) {
      var id = escapeHtml(item.id);
      var flags = (item.has_reason ? '<span class="mini-flag">含解析</span>' : '') +
        (item.has_images ? '<span class="mini-flag">含图</span>' : '');
      return '<tr>' +
        '<td class="col-id">#' + id + '</td>' +
        '<td><span class="chip chip-qtype">' + escapeHtml(qtypeLabel(item.qtype)) + '</span></td>' +
        '<td class="col-question"><button class="q-link" type="button" data-open="' + id + '">' +
        '<span class="clamp-2">' + escapeHtml(item.question) + '</span></button>' + flags + '</td>' +
        '<td class="col-answer"><span class="answer-inline">' + escapeHtml(item.answer) + '</span></td>' +
        '<td><span class="chip chip-source ' + sourceClass(item.source) + '">' + escapeHtml(sourceLabel(item.source)) + '</span></td>' +
        '<td class="col-num">' + Number(item.hits || 0) + '</td>' +
        '<td class="col-time muted">' + escapeHtml(formatTime(item.updated_at)) + '</td>' +
        '<td class="col-actions">' +
        '<button class="btn ghost small" type="button" data-open="' + id + '">详情</button>' +
        '<button class="btn danger-ghost small" type="button" data-del="' + id + '">删除</button>' +
        '</td></tr>';
    }).join('');
    return '<div class="table-wrap"><table>' +
      '<thead><tr><th>ID</th><th>题型</th><th>题目</th><th>答案</th><th>来源</th><th>命中</th><th>更新时间</th><th>操作</th></tr></thead>' +
      '<tbody>' + rows + '</tbody></table></div>';
  }

  function renderCards(items) {
    if (!items.length) return emptyState();
    var cards = items.map(function (item) {
      var id = escapeHtml(item.id);
      var opts = splitOptionLines(item.options);
      var optPreview = opts.length
        ? opts.slice(0, 4).map(function (opt) { return escapeHtml(cleanOptionText(opt)); }).join(' · ')
        : '';
      var flags = (item.has_reason ? '<span class="chip chip-flag sm">含解析</span>' : '') +
        (item.has_images ? '<span class="chip chip-flag sm">含图片</span>' : '');
      return '<article class="q-card" data-open="' + id + '" tabindex="0" role="button">' +
        '<div class="q-card-top"><div class="chip-row">' +
        '<span class="chip chip-qtype">' + escapeHtml(qtypeLabel(item.qtype)) + '</span>' +
        '<span class="chip chip-source ' + sourceClass(item.source) + '">' + escapeHtml(sourceLabel(item.source)) + '</span>' +
        flags + '</div>' +
        '<button class="icon-btn small danger-ghost" type="button" data-del="' + id + '" title="删除" aria-label="删除题目">' +
        '<svg class="ico"><use href="#ic-trash"></use></svg></button></div>' +
        '<div class="q-card-question">' + escapeHtml(item.question) + '</div>' +
        (optPreview ? '<div class="q-card-options">' + optPreview + '</div>' : '') +
        '<div class="q-card-answer"><span class="q-card-answer-label">答案</span><span>' + escapeHtml(item.answer) + '</span></div>' +
        '<div class="q-card-foot"><span>#' + id + (item.model ? ' · ' + escapeHtml(item.model) : '') + '</span>' +
        '<span>命中 ' + Number(item.hits || 0) + '</span></div>' +
        '</article>';
    }).join('');
    return '<div class="card-grid">' + cards + '</div>';
  }

  function renderCompact(items) {
    if (!items.length) return emptyState();
    var rows = items.map(function (item) {
      var id = escapeHtml(item.id);
      return '<div class="compact-row" data-open="' + id + '" tabindex="0" role="button">' +
        '<span class="compact-id">#' + id + '</span>' +
        '<span class="chip chip-qtype sm">' + escapeHtml(qtypeLabel(item.qtype)) + '</span>' +
        '<span class="compact-question" title="' + escapeHtml(item.question) + '">' + escapeHtml(item.question) + '</span>' +
        '<span class="compact-answer" title="' + escapeHtml(item.answer) + '">' + escapeHtml(item.answer) + '</span>' +
        '<span class="compact-hits">命中 ' + Number(item.hits || 0) + '</span>' +
        '</div>';
    }).join('');
    return '<div class="compact-list">' + rows + '</div>';
  }

  function renderBank() {
    var total = state.total;
    var start = total ? (state.page - 1) * state.pageSize + 1 : 0;
    var end = total ? Math.min(total, state.page * state.pageSize) : 0;
    el('b-range').textContent = '第 ' + start + '–' + end + ' 条，共 ' + total + ' 条';
    el('b-page').textContent = '第 ' + state.page + ' / ' + state.pages + ' 页';
    var viewText = state.view === 'table' ? '表格视图' : (state.view === 'cards' ? '卡片视图' : '紧凑视图');
    el('b-info').textContent = '共 ' + total + ' 条题目 · ' + viewText;
    el('b-first').disabled = state.page <= 1;
    el('b-prev').disabled = state.page <= 1;
    el('b-next').disabled = state.page >= state.pages;
    el('b-last').disabled = state.page >= state.pages;
    el('b-jump').max = String(state.pages);
    el('b-jump').value = String(state.page);

    var html = '';
    if (state.view === 'cards') html = renderCards(state.items);
    else if (state.view === 'compact') html = renderCompact(state.items);
    else html = renderTable(state.items);
    el('b-content').innerHTML = html;
    el('b-content').classList.remove('loading');
  }

  async function loadBank() {
    var params = new URLSearchParams();
    params.set('page', String(state.page));
    params.set('page_size', String(state.pageSize));
    if (state.keyword) params.set('q', state.keyword);
    if (state.qtype) params.set('qtype', state.qtype);
    if (state.source) params.set('source', state.source);
    params.set('sort', state.sort);

    el('b-content').classList.add('loading');
    el('b-info').textContent = '加载中…';
    try {
      var data = await api('/api/questions?' + params.toString());
      if (data.page > data.pages && state.page > 1) {
        state.page = Math.max(1, data.pages);
        return loadBank();
      }
      state.page = data.page;
      state.pages = data.pages;
      state.total = data.total;
      state.items = data.items || [];
      renderBank();
    } catch (err) {
      el('b-content').classList.remove('loading');
      el('b-info').textContent = '加载失败';
      el('b-content').innerHTML = '<div class="alert err">' + escapeHtml(err.message) + '</div>';
      toast(err.message, 'err');
    }
  }

  function setBankView(view) {
    if (['table', 'cards', 'compact'].indexOf(view) === -1) view = 'table';
    state.view = view;
    storageSet(VIEW_KEY, view);
    document.querySelectorAll('.seg-btn[data-view]').forEach(function (btn) {
      var active = btn.dataset.view === view;
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
    renderBank();
  }

  async function deleteQuestion(id) {
    if (!window.confirm('确定删除这道题？删除后不可恢复。')) return;
    try {
      await api('/api/questions/' + id, { method: 'DELETE' });
      toast('已删除题目', 'ok');
      if (state.detailId !== null && Number(state.detailId) === Number(id)) closeDetail();
      if (state.items.length === 1 && state.page > 1) state.page -= 1;
      await loadBank();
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
      state.page = 1;
      await loadBank();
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
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      setTimeout(function () { URL.revokeObjectURL(link.href); }, 1000);
      toast('已导出 ' + data.items.length + ' 条', 'ok');
    } catch (err) {
      toast(err.message, 'err');
    }
  }

  // ---------------------------------------------------------------- 题目详情 / 编辑

  function ensureImages(value) {
    if (Array.isArray(value)) {
      return value.map(function (item) { return String(item || '').trim(); }).filter(Boolean);
    }
    if (typeof value === 'string' && value.trim()) {
      try {
        var parsed = JSON.parse(value);
        if (Array.isArray(parsed)) {
          return parsed.map(function (item) { return String(item || '').trim(); }).filter(Boolean);
        }
      } catch (err) { /* single url */ }
      return [value.trim()];
    }
    return [];
  }

  function safeImageUrl(value) {
    return /^(data:image\/|https?:\/\/)/i.test(String(value || '').trim());
  }

  function openDetailOverlay() {
    var overlay = el('detail-overlay');
    overlay.classList.add('open');
    overlay.setAttribute('aria-hidden', 'false');
    document.body.classList.add('modal-open');
  }

  function closeDetail() {
    var overlay = el('detail-overlay');
    overlay.classList.remove('open');
    overlay.setAttribute('aria-hidden', 'true');
    document.body.classList.remove('modal-open');
    state.detailId = null;
    state.detail = null;
    state.detailMode = 'view';
    state.detailIndex = -1;
  }

  function qtypeOptionsHtml(selected) {
    var selectedKey = normalizeQtypeKey(selected || '');
    var options = [
      ['', '未分类'],
      ['single', '单选题'],
      ['multiple', '多选题'],
      ['judgement', '判断题'],
      ['completion', '填空题'],
      ['essay', '简答题']
    ];
    return options.map(function (pair) {
      return '<option value="' + pair[0] + '"' + (pair[0] === selectedKey ? ' selected' : '') + '>' + pair[1] + '</option>';
    }).join('');
  }

  function sourceOptionsHtml(selected) {
    var selectedKey = String(selected || 'manual').toLowerCase();
    if (['ai', 'import', 'manual'].indexOf(selectedKey) === -1) selectedKey = 'manual';
    var options = [['manual', '人工'], ['import', '导入'], ['ai', 'AI']];
    return options.map(function (pair) {
      return '<option value="' + pair[0] + '"' + (pair[0] === selectedKey ? ' selected' : '') + '>' + pair[1] + '</option>';
    }).join('');
  }

  function detailCopyText(detail) {
    var lines = ['题目：' + (detail.question || '')];
    if (detail.qtype) lines.push('题型：' + qtypeLabel(detail.qtype));
    var options = splitOptionLines(detail.options);
    if (options.length) {
      lines.push('选项：');
      options.forEach(function (opt, index) {
        lines.push(String.fromCharCode(65 + index) + '. ' + cleanOptionText(opt));
      });
    }
    lines.push('答案：' + (detail.answer || ''));
    if (detail.reason) lines.push('解析：' + detail.reason);
    if (detail.note) lines.push('备注：' + detail.note);
    return lines.join('\n');
  }

  function renderDetailView(detail) {
    var id = detail.id;
    el('d-title').textContent = '题目详情';
    el('d-subtitle').textContent = '#' + id + ' · ' + qtypeLabel(detail.qtype) + ' · ' + sourceLabel(detail.source);

    var rawQtype = rawQtypeLabel(detail.raw_qtype);
    var images = ensureImages(detail.images).filter(safeImageUrl);
    var options = splitOptionLines(detail.options);

    var html = '<div class="detail-chip-line">' +
      '<span class="chip chip-qtype">' + escapeHtml(qtypeLabel(detail.qtype)) + '</span>' +
      '<span class="chip chip-source ' + sourceClass(detail.source) + '">' + escapeHtml(sourceLabel(detail.source)) + '</span>' +
      (detail.has_reason || detail.reason ? '<span class="chip chip-flag">含解析</span>' : '') +
      (images.length ? '<span class="chip chip-flag">含图片</span>' : '') +
      (rawQtype ? '<span class="raw-qtype-hint">原始题型：' + escapeHtml(rawQtype) + '</span>' : '') +
      '</div>';

    html += '<div class="detail-section"><h3 class="section-title">完整题干</h3>' +
      '<div class="detail-question">' + escapeHtml(detail.question || '') + '</div></div>';

    if (options.length) {
      html += '<div class="detail-section"><h3 class="section-title">选项</h3><div class="option-list">' +
        options.map(function (opt, index) {
          var correct = isCorrectOption(opt, index, detail.answer, detail.qtype, options.length);
          return '<div class="option-item' + (correct ? ' correct' : '') + '">' +
            '<span class="option-letter">' + String.fromCharCode(65 + index) + '</span>' +
            '<span class="option-text">' + escapeHtml(cleanOptionText(opt)) + '</span>' +
            (correct ? '<svg class="ico option-check"><use href="#ic-check"></use></svg>' : '') +
            '</div>';
        }).join('') +
        '</div></div>';
    }

    html += '<div class="detail-section"><h3 class="section-title">标准答案</h3>' +
      '<div class="detail-answer-card"><span class="answer-value">' + escapeHtml(detail.answer || '-') + '</span></div></div>';

    if (images.length) {
      html += '<div class="detail-section"><h3 class="section-title">随题图片 <span class="section-count">' + images.length + '</span></h3>' +
        '<div class="image-grid">' + images.map(function (src, index) {
          var safe = escapeHtml(src);
          return '<a class="image-thumb" href="' + safe + '" target="_blank" rel="noopener noreferrer">' +
            '<img src="' + safe + '" alt="随题图片 ' + (index + 1) + '" loading="lazy"></a>';
        }).join('') + '</div></div>';
    }

    html += '<div class="detail-section"><h3 class="section-title">AI 解析</h3>' +
      (detail.reason
        ? '<div class="reason-box">' + escapeHtml(detail.reason) + '</div>'
        : '<p class="muted">暂无解析</p>') + '</div>';

    html += '<div class="detail-section"><h3 class="section-title">备注</h3>' +
      (detail.note
        ? '<div class="note-box">' + escapeHtml(detail.note) + '</div>'
        : '<p class="muted">暂无备注</p>') + '</div>';

    html += '<div class="detail-section"><details class="raw-details"><summary>AI 原始输出</summary>' +
      '<pre class="raw-pre">' + escapeHtml(detail.raw_output || '暂无 AI 原始输出') + '</pre></details></div>';

    var meta = [
      ['题目 ID', '#' + id],
      ['中文题型', qtypeLabel(detail.qtype)],
      ['来源', sourceLabel(detail.source)],
      ['模型', detail.model || '-'],
      ['置信度', Math.round(Number(detail.confidence || 0) * 100) + '%'],
      ['命中次数', String(detail.hits || 0)],
      ['创建时间', formatTime(detail.created_at)],
      ['更新时间', formatTime(detail.updated_at)]
    ];
    html += '<div class="detail-section"><h3 class="section-title">元数据</h3><div class="meta-grid">' +
      meta.map(function (row) {
        return '<div class="meta-item"><span class="meta-key">' + escapeHtml(row[0]) + '</span>' +
          '<span class="meta-val">' + escapeHtml(row[1]) + '</span></div>';
      }).join('') + '</div></div>';

    el('detail-content').innerHTML = html;

    var canPrev = state.detailIndex > 0 || (state.detailIndex === 0 && state.page > 1);
    var canNext = (state.detailIndex >= 0 && state.detailIndex < state.items.length - 1) || (state.detailIndex >= 0 && state.page < state.pages);
    el('detail-footer').innerHTML =
      '<div class="sheet-foot-left">' +
      '<button class="btn outlined small" type="button" data-action="prev"' + (canPrev ? '' : ' disabled') + '><svg class="ico sm"><use href="#ic-chevron-left"></use></svg>上一题</button>' +
      '<button class="btn outlined small" type="button" data-action="next"' + (canNext ? '' : ' disabled') + '>下一题<svg class="ico sm"><use href="#ic-chevron-right"></use></svg></button>' +
      '</div><div class="sheet-foot-right">' +
      '<button class="btn ghost small" type="button" data-action="copy"><svg class="ico sm"><use href="#ic-copy"></use></svg>复制</button>' +
      '<button class="btn tonal small" type="button" data-action="edit"><svg class="ico sm"><use href="#ic-edit"></use></svg>编辑</button>' +
      '<button class="btn danger-ghost small" type="button" data-action="delete"><svg class="ico sm"><use href="#ic-trash"></use></svg>删除</button>' +
      '</div>';
  }

  function renderDetailForm(detail) {
    var isEdit = state.detailMode === 'edit' && detail;
    el('d-title').textContent = isEdit ? '编辑题目' : '新增题目';
    el('d-subtitle').textContent = isEdit
      ? '#' + detail.id + ' · 保存后自动重算匹配键并刷新索引'
      : '填写题目信息并保存到本地题库';

    var html = '<form id="d-form" class="detail-form" autocomplete="off">' +
      '<div class="form-error" id="d-form-error" hidden></div>' +
      '<label class="field"><span class="field-label">题干 *</span>' +
      '<textarea id="d-question" rows="4" required placeholder="输入完整题干">' + escapeHtml(detail ? detail.question : '') + '</textarea></label>' +
      '<label class="field"><span class="field-label">选项（每行一个，可留空）</span>' +
      '<textarea id="d-options" rows="5" placeholder="A. 选项一&#10;B. 选项二">' + escapeHtml(detail ? detail.options : '') + '</textarea></label>' +
      '<div class="form-grid-2">' +
      '<label class="field"><span class="field-label">答案 *</span>' +
      '<input id="d-answer" required value="' + escapeHtml(detail ? detail.answer : '') + '" placeholder="如 A / AC / 对 / 北京"></label>' +
      '<label class="field"><span class="field-label">题型</span>' +
      '<select id="d-qtype">' + qtypeOptionsHtml(detail ? detail.qtype : '') + '</select></label>' +
      '<label class="field"><span class="field-label">来源</span>' +
      '<select id="d-source">' + sourceOptionsHtml(detail ? detail.source : 'manual') + '</select></label>' +
      '<label class="field"><span class="field-label">AI 解析 / reason</span>' +
      '<textarea id="d-reason" rows="3" placeholder="记录 AI 或人工补充的解析">' + escapeHtml(detail ? detail.reason : '') + '</textarea></label>' +
      '</div>' +
      '<label class="field"><span class="field-label">备注</span>' +
      '<textarea id="d-note" rows="2" placeholder="可选备注">' + escapeHtml(detail ? detail.note : '') + '</textarea></label>' +
      '</form>';
    el('detail-content').innerHTML = html;
    el('detail-footer').innerHTML =
      '<div class="sheet-foot-left">' +
      '<button class="btn ghost" type="button" data-action="cancel">取消</button>' +
      '</div><div class="sheet-foot-right">' +
      '<button class="btn filled" type="button" data-action="save" id="d-save"><svg class="ico sm"><use href="#ic-check"></use></svg>保存</button>' +
      '</div>';
  }

  function renderDetail() {
    if (state.detailMode === 'create') {
      renderDetailForm(null);
      return;
    }
    if (!state.detail) return;
    if (state.detailMode === 'edit') renderDetailForm(state.detail);
    else renderDetailView(state.detail);
  }

  async function openQuestionDetail(id) {
    state.detailId = Number(id);
    state.detail = null;
    state.detailMode = 'view';
    state.detailIndex = -1;
    for (var i = 0; i < state.items.length; i++) {
      if (Number(state.items[i].id) === Number(id)) { state.detailIndex = i; break; }
    }
    openDetailOverlay();
    el('d-title').textContent = '题目详情';
    el('d-subtitle').textContent = '加载中…';
    el('detail-content').innerHTML = '<div class="detail-loading"><span class="spinner"></span> 正在加载题目详情…</div>';
    el('detail-footer').innerHTML = '';
    try {
      var data = await api('/api/questions/' + id);
      if (Number(state.detailId) !== Number(id)) return;
      state.detail = data;
      renderDetail();
    } catch (err) {
      if (Number(state.detailId) !== Number(id)) return;
      closeDetail();
      toast(err.message, 'err');
    }
  }

  async function stepDetail(delta) {
    if (!state.detail || state.detailMode !== 'view') return;
    var targetIndex = state.detailIndex + delta;
    if (targetIndex >= 0 && targetIndex < state.items.length) {
      await openQuestionDetail(state.items[targetIndex].id);
      return;
    }
    var targetPage = state.page + delta;
    if (targetPage < 1 || targetPage > state.pages) return;
    state.page = targetPage;
    await loadBank();
    if (!state.items.length) return;
    var nextId = delta > 0 ? state.items[0].id : state.items[state.items.length - 1].id;
    await openQuestionDetail(nextId);
  }

  async function copyDetailQuestion() {
    if (!state.detail) return;
    try {
      await copyText(detailCopyText(state.detail));
      toast('已复制题目与答案', 'ok');
    } catch (err) {
      toast(err.message, 'err');
    }
  }

  async function saveDetail() {
    var question = el('d-question') ? el('d-question').value.trim() : '';
    var options = el('d-options') ? el('d-options').value : '';
    var answer = el('d-answer') ? el('d-answer').value.trim() : '';
    var qtype = el('d-qtype') ? el('d-qtype').value : '';
    var source = el('d-source') ? el('d-source').value : 'manual';
    var reason = el('d-reason') ? el('d-reason').value : '';
    var note = el('d-note') ? el('d-note').value : '';

    if (!question || !answer) {
      toast('题干和答案不能为空', 'warn');
      return;
    }

    var saveBtn = el('d-save');
    if (saveBtn) saveBtn.disabled = true;
    var payload = {
      question: question,
      options: options,
      answer: answer,
      qtype: qtype,
      source: source,
      reason: reason,
      note: note
    };

    try {
      if (state.detailMode === 'edit' && state.detailId !== null) {
        var updated = await api('/api/questions/' + state.detailId, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        state.detail = updated;
        state.detailMode = 'view';
        toast('已保存修改', 'ok');
        await loadBank();
        state.detailIndex = -1;
        for (var i = 0; i < state.items.length; i++) {
          if (Number(state.items[i].id) === Number(updated.id)) { state.detailIndex = i; break; }
        }
        renderDetail();
        loadDash().catch(function () {});
      } else {
        await api('/api/questions', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        toast('已新增题目', 'ok');
        closeDetail();
        state.page = 1;
        await loadBank();
        loadDash().catch(function () {});
      }
    } catch (err) {
      var errorBox = el('d-form-error');
      if (errorBox) {
        errorBox.hidden = false;
        errorBox.textContent = err.message;
      }
      toast(err.message, 'err');
    } finally {
      if (saveBtn) saveBtn.disabled = false;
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
        '<td class="muted nowrap">' + escapeHtml(formatTime(item.created_at)) + '</td>' +
        '<td class="col-question"><div class="clamp-2" title="' + escapeHtml(item.question) + '">' + escapeHtml(item.question) + '</div></td>' +
        '<td><span class="chip ' + (item.hit ? 'chip-ok' : 'chip-error') + '">' + (item.hit ? '命中' : '未命中') + '</span></td>' +
        '<td><span class="chip chip-source ' + sourceClass(item.source) + '">' + escapeHtml(sourceLabel(item.source)) + '</span></td>' +
        '<td>' + Number(item.score || 0).toFixed(2) + '</td>' +
        '<td class="nowrap">' + Number(item.latency_ms || 0) + ' ms</td>' +
        '<td class="col-question"><div class="clamp-2" title="' + escapeHtml(extra) + '">' + escapeHtml(extra) + '</div></td>' +
        '</tr>';
    }).join('');
  }

  async function clearLogs() {
    if (!window.confirm('确定清空调用日志？')) return;
    try {
      await api('/api/logs/clear', { method: 'POST' });
      toast('日志已清空', 'ok');
      loadLogs().catch(function (err) { toast(err.message, 'err'); });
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
      await copyText(state.configText);
      toast('已复制，去 OCS 题库配置里粘贴', 'ok');
    } catch (err) {
      toast(err.message, 'err');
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
    if (!PAGE_META[name]) name = 'dash';
    state.tab = name;
    document.querySelectorAll('[data-tab]').forEach(function (tab) {
      tab.classList.toggle('active', tab.dataset.tab === name);
    });
    document.querySelectorAll('.panel').forEach(function (panel) {
      panel.classList.toggle('active', panel.id === 'panel-' + name);
    });
    el('page-title').textContent = PAGE_META[name].title;
    el('page-subtitle').textContent = PAGE_META[name].sub;
    if (loaders[name]) {
      Promise.resolve().then(loaders[name]).catch(function (err) { toast(err.message, 'err'); });
    }
  }

  function refreshCurrent() {
    switchTab(state.tab);
  }

  // ---------------------------------------------------------------- 绑定

  function initBankControls() {
    el('b-page-size').value = String(state.pageSize);
    document.querySelectorAll('.seg-btn[data-view]').forEach(function (btn) {
      var active = btn.dataset.view === state.view;
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
  }

  function bindBank() {
    var keyInput = el('b-key');
    var clearBtn = el('b-clear');

    function updateClear() {
      clearBtn.hidden = !keyInput.value;
    }
    function runSearch(immediate) {
      clearTimeout(state.searchTimer);
      var apply = function () {
        state.keyword = keyInput.value.trim();
        state.page = 1;
        loadBank();
      };
      if (immediate) apply();
      else state.searchTimer = setTimeout(apply, 300);
    }

    keyInput.addEventListener('input', function () { updateClear(); runSearch(false); });
    keyInput.addEventListener('keydown', function (event) {
      if (event.key === 'Enter') {
        event.preventDefault();
        runSearch(true);
      } else if (event.key === 'Escape') {
        keyInput.value = '';
        updateClear();
        runSearch(true);
      }
    });
    clearBtn.addEventListener('click', function () {
      keyInput.value = '';
      updateClear();
      runSearch(true);
      keyInput.focus();
    });

    el('b-qtype').addEventListener('change', function () {
      state.qtype = this.value;
      state.page = 1;
      loadBank();
    });
    el('b-source').addEventListener('change', function () {
      state.source = this.value;
      state.page = 1;
      loadBank();
    });
    el('b-sort').addEventListener('change', function () {
      state.sort = this.value || 'updated_desc';
      state.page = 1;
      loadBank();
    });
    el('b-page-size').addEventListener('change', function () {
      var n = parseInt(this.value, 10);
      state.pageSize = PAGE_SIZES.indexOf(n) >= 0 ? n : 50;
      storageSet(PAGE_SIZE_KEY, String(state.pageSize));
      state.page = 1;
      loadBank();
    });
    document.querySelectorAll('.seg-btn[data-view]').forEach(function (btn) {
      btn.addEventListener('click', function () { setBankView(btn.dataset.view); });
    });

    el('b-first').addEventListener('click', function () {
      if (state.page > 1) { state.page = 1; loadBank(); }
    });
    el('b-prev').addEventListener('click', function () {
      if (state.page > 1) { state.page -= 1; loadBank(); }
    });
    el('b-next').addEventListener('click', function () {
      if (state.page < state.pages) { state.page += 1; loadBank(); }
    });
    el('b-last').addEventListener('click', function () {
      if (state.page < state.pages) { state.page = state.pages; loadBank(); }
    });
    function jumpToPage() {
      var n = parseInt(el('b-jump').value, 10);
      if (!isFinite(n)) { el('b-jump').value = String(state.page); return; }
      n = Math.max(1, Math.min(state.pages, n));
      if (n === state.page) { el('b-jump').value = String(state.page); return; }
      state.page = n;
      loadBank();
    }
    el('b-jump-btn').addEventListener('click', jumpToPage);
    el('b-jump').addEventListener('keydown', function (event) {
      if (event.key === 'Enter') { event.preventDefault(); jumpToPage(); }
    });

    el('b-add').addEventListener('click', function () {
      state.detailId = null;
      state.detail = null;
      state.detailMode = 'create';
      state.detailIndex = -1;
      openDetailOverlay();
      renderDetail();
      var first = el('d-question');
      if (first) first.focus();
    });
    el('b-export').addEventListener('click', exportBank);
    el('b-purge').addEventListener('click', purgeAI);

    el('b-content').addEventListener('click', function (event) {
      var delBtn = event.target.closest('[data-del]');
      if (delBtn) {
        event.stopPropagation();
        deleteQuestion(delBtn.dataset.del);
        return;
      }
      var openNode = event.target.closest('[data-open]');
      if (openNode) openQuestionDetail(Number(openNode.dataset.open));
    });
    el('b-content').addEventListener('keydown', function (event) {
      if (event.key !== 'Enter' && event.key !== ' ') return;
      if (event.target.closest('button, a, input, select, textarea')) return;
      var openNode = event.target.closest('[data-open]');
      if (openNode) {
        event.preventDefault();
        openQuestionDetail(Number(openNode.dataset.open));
      }
    });
  }

  function bindDetail() {
    var overlay = el('detail-overlay');
    overlay.addEventListener('click', function (event) {
      if (event.target === overlay) {
        closeDetail();
        return;
      }
      var actionBtn = event.target.closest('[data-action]');
      if (!actionBtn) return;
      var action = actionBtn.dataset.action;
      if (action === 'close') {
        closeDetail();
      } else if (action === 'prev') {
        stepDetail(-1);
      } else if (action === 'next') {
        stepDetail(1);
      } else if (action === 'edit') {
        state.detailMode = 'edit';
        renderDetail();
      } else if (action === 'copy') {
        copyDetailQuestion();
      } else if (action === 'delete') {
        if (state.detail) deleteQuestion(state.detail.id);
      } else if (action === 'cancel') {
        if (state.detailMode === 'create') {
          closeDetail();
        } else {
          state.detailMode = 'view';
          renderDetail();
        }
      } else if (action === 'save') {
        saveDetail();
      }
    });

    overlay.addEventListener('submit', function (event) {
      if (event.target && event.target.id === 'd-form') {
        event.preventDefault();
        saveDetail();
      }
    });

    document.addEventListener('keydown', function (event) {
      if (!overlay.classList.contains('open')) return;
      if (event.key === 'Escape') {
        closeDetail();
        return;
      }
      if (state.detailMode !== 'view') return;
      var tag = event.target && event.target.tagName ? event.target.tagName : '';
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
      if (event.key === 'ArrowLeft') stepDetail(-1);
      else if (event.key === 'ArrowRight') stepDetail(1);
    });
  }

  function bind() {
    document.querySelectorAll('[data-tab]').forEach(function (tab) {
      tab.addEventListener('click', function () { switchTab(tab.dataset.tab); });
    });

    el('refresh-btn').addEventListener('click', refreshCurrent);
    el('theme-btn').addEventListener('click', toggleTheme);
    el('token-btn').addEventListener('click', function () {
      var input = window.prompt('访问令牌 TOKEN（留空表示清除）', token());
      if (input === null) return;
      storageSet(TOKEN_KEY, input.trim());
      toast(input.trim() ? '令牌已保存' : '令牌已清除', 'ok');
      refreshCurrent();
    });

    el('ping-btn').addEventListener('click', function () { pingAI('ping-info', 'ping-btn'); });
    el('a-save').addEventListener('click', saveAISettings);
    el('a-reload').addEventListener('click', reloadAISettings);
    el('a-ping').addEventListener('click', function () { pingAI('a-info', 'a-ping'); });
    el('s-btn').addEventListener('click', doSearch);
    el('s-result').addEventListener('click', function (event) {
      var btn = event.target.closest('[data-open-qid]');
      if (btn) openQuestionDetail(Number(btn.dataset.openQid));
    });
    el('i-btn').addEventListener('click', doImport);
    el('l-refresh').addEventListener('click', function () {
      loadLogs().catch(function (err) { toast(err.message, 'err'); });
    });
    el('l-clear').addEventListener('click', clearLogs);
    el('c-copy').addEventListener('click', copyConfig);
    el('c-refresh').addEventListener('click', loadConfig);

    bindBank();
    bindDetail();
    initBankControls();
  }

  initTheme();
  var started = false;
  function startApp() {
    if (started) return;
    started = true;
    bind();
    switchTab('dash');
  }
  document.addEventListener('DOMContentLoaded', startApp);
  if (document.readyState !== 'loading') startApp();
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
