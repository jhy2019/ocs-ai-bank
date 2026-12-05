"""OpenAI 兼容的 AI 客户端（DeepSeek / 通义 / Ollama / one-api 均可）。

职责：
- 拼提示词（题型 + 题干 + 选项 + 图片）；
- 调 /chat/completions，带超时、并发上限、有限重试；
- 把模型输出解析成 {answer, confidence, reason}，容错代码块 / 纯文本 / 带前缀等格式。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass

import httpx

from .config import Settings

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
