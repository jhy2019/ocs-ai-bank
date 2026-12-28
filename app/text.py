"""题干 / 选项的归一化、相似度与答案规范化。

设计原则：
- 归一化只服务「匹配」，交给 AI 和展示给用户的仍然是原题；
- 中文按字（bigram）+ 编辑距离混合打分，英文/数字统一小写；
- 归一化结果直接当题库唯一键，所以同一道题只存一份。
"""

from __future__ import annotations

import hashlib
import json
import re
from difflib import SequenceMatcher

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
