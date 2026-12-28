"""OCS AnswererWrapper 适配层。

- 把 OCS 发来的 title/options/type/images 解析成内部 SearchQuery；
- 把内部 Outcome 转成 OCS handler 能读的 JSON；
- 生成可直接粘贴到 OCS「题库配置」里的 JSON 数组。

OCS 的 data 里可能残留未替换的 ${options} 之类的占位符，这里统一当空值处理。
"""

from __future__ import annotations

import json

from .service import Outcome, SearchQuery
from .text import extract_data_urls, is_empty_value, normalize_qtype, split_options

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
