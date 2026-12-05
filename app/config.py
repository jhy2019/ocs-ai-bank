"""运行配置：全部来自环境变量 / .env 文件。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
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
