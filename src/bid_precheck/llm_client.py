"""同步模型调用。调用方负责把不可信文档单独包裹，再拼入提示词。"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import logging
import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from html import escape
from typing import TYPE_CHECKING, Protocol, get_args
from uuid import UUID

import openai
from pydantic import BaseModel, ValidationError
from pydantic_core import ErrorType

from . import tracing
from .config import ReasoningEffort, Settings

if TYPE_CHECKING:
    import httpx

logger = logging.getLogger(__name__)


class ModelError(Exception):
    """只向调用方暴露固定消息。"""


class ModelConfigError(ModelError):
    """客户端配置不完整。"""


class ModelTransientError(ModelError):
    """网络、超时、限流或上游服务暂不可用。"""


class ModelPermanentError(ModelError):
    """鉴权、请求参数等不可重试错误。"""


class ModelOutputError(ModelError):
    """截断或无法按约定解析的模型输出。保留用量，不携带响应正文。"""

    def __init__(self, *args, usage: ModelUsage | None = None):
        super().__init__(*args)
        self.usage = usage
        self.cost_cny = usage.cost_cny if usage else Decimal(0)


@dataclass(frozen=True)
class ModelRequest:
    tenant_id: str | UUID
    system_prompt: str = field(repr=False)
    user_prompt: str = field(repr=False)
    response_model: type[BaseModel] | None = None
    json_mode: bool = True
    temperature: float = 0.0
    max_tokens: int | None = None
    purpose: str = "generic"
    sanitize_pii: bool = True
    images_base64: tuple[tuple[str, bytes], ...] = field(default=(), repr=False)
    reasoning_effort: ReasoningEffort | None = None
    cache_key: str | None = None
    should_stop: Callable[[], bool] | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class ModelUsage:
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_cny: Decimal
    cached_tokens: int = 0
    reasoning_tokens: int = 0
    usage_known: bool = True


@dataclass(frozen=True)
class ModelResponse:
    content: str = field(repr=False)
    parsed: BaseModel | None = field(repr=False)
    model: str
    usage: ModelUsage
    finish_reason: str | None
    pii_redaction_count: int
    retries: int


class ModelClient(Protocol):
    def call(self, request: ModelRequest) -> ModelResponse: ...


_XML_NAME = re.compile(r"[a-z][a-z0-9_-]*")


def wrap_untrusted_document(
    text: str,
    *,
    tag: str = "untrusted_tender_page",
    attrs: dict[str, str | int] | None = None,
) -> str:
    attrs = attrs or {}
    if not _XML_NAME.fullmatch(tag) or any(not _XML_NAME.fullmatch(k) for k in attrs):
        raise ValueError("非法的 XML 标签或属性名")
    attributes = "".join(f' {k}="{escape(str(v))}"' for k, v in attrs.items())
    return f"<{tag}{attributes}>{escape(text)}</{tag}>"


_PROVINCES = frozenset(
    "11 12 13 14 15 21 22 23 31 32 33 34 35 36 37 41 42 43 44 45 46 "
    "50 51 52 53 54 61 62 63 64 65 71 81 82".split()
)
_ID_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_ID_CARD = re.compile(r"(?<!\d)[0-9]{6}(?:19|20)[0-9]{9}[0-9Xx](?!\d)")
_PHONE = re.compile(r"(?<![\d.-])1[3-9][0-9]{9}(?![\d-]|\.\d)")
_EMAIL = re.compile(
    r"(?<![a-zA-Z0-9._%+-])[a-zA-Z0-9_%+-]+(?:\.[a-zA-Z0-9_%+-]+)*"
    r"@(?:[a-zA-Z0-9-]+\.)+[a-zA-Z]{2,}(?![a-zA-Z0-9_-])"
)
_CARD = re.compile(r"(?<![\d.-])[0-9]{16,19}(?![\d-]|\.\d)")
_PERSONAL_CARD = re.compile(r"(?:个人银行卡|银行卡号|个人卡号)")
_PUBLIC_ACCOUNT = re.compile(r"对公|保证金|公司|企业|单位|公共账户|基本户")


def _valid_id(number: str) -> bool:
    if number[:2] not in _PROVINCES:
        return False
    try:
        born = date(int(number[6:10]), int(number[10:12]), int(number[12:14]))
    except ValueError:
        return False
    checksum = sum(int(n) * weight for n, weight in zip(number, _ID_WEIGHTS))
    return born <= date.today() and number[-1].upper() == "10X98765432"[checksum % 11]


def _personal_card(match: re.Match[str]) -> bool:
    text, start, end = match.string, match.start(), match.end()
    # 不跨句借用前一个收款人的标签。对公语境优先，即使号码碰巧通过 Luhn。
    context = re.split(r"[。；;]", text[max(0, start - 40):start])[-1]
    before = re.split(r"[，,\n]", context.rstrip())[-1]
    after = re.split(r"[。；;，,\n]", text[end:end + 16])[0]
    if _PUBLIC_ACCOUNT.search(before) or _PUBLIC_ACCOUNT.search(after):
        return False
    if "个人" not in before and _PUBLIC_ACCOUNT.search(context):
        return False
    if not (_PERSONAL_CARD.search(before[-16:]) or re.match(r"\s*[（(]\s*个人银行卡", after)):
        return False
    total = 0
    for index, digit in enumerate(reversed(match.group())):
        value = int(digit) * (2 if index % 2 else 1)
        total += value - 9 if value > 9 else value
    return total % 10 == 0


def redact_pii(text: str) -> tuple[str, int]:
    """只替换可确定的个人信息，返回替换后的文本和实际命中数。"""
    text, count = _EMAIL.subn("[PII:EMAIL]", text)

    def checked_id(match: re.Match[str]) -> str:
        nonlocal count
        if _valid_id(match.group()):
            count += 1
            return "[PII:ID_CARD]"
        return match.group()

    def checked_card(match: re.Match[str]) -> str:
        nonlocal count
        if _personal_card(match):
            count += 1
            return "[PII:BANK_CARD]"
        return match.group()

    text = _ID_CARD.sub(checked_id, text)
    text = _CARD.sub(checked_card, text)
    text, phones = _PHONE.subn("[PII:PHONE]", text)
    return text, count + phones


class ConcurrencyLimiter:
    """同一把条件锁下同时取得两种额度，等待租户槽位期间不占全局额度。"""

    def __init__(self, global_max: int, tenant_max: int):
        if not 1 <= tenant_max <= global_max:
            raise ValueError("并发上限必须满足 1 <= tenant_max <= global_max")
        self._global_max = global_max
        self._tenant_max = tenant_max
        self._condition = threading.Condition()
        self._total = 0
        self._tenants: Counter[str] = Counter()

    @contextmanager
    def acquire(self, tenant_id: str | UUID, *, should_stop: Callable[[], bool] | None = None) -> Iterator[None]:
        key = str(tenant_id)
        while True:
            # 回调可能自行加锁，不能持有全局条件锁执行。
            if should_stop is not None and should_stop():
                raise CancelledError()
            with self._condition:
                if self._total < self._global_max and self._tenants[key] < self._tenant_max:
                    self._total += 1
                    self._tenants[key] += 1
                    break
                self._condition.wait(timeout=0.25 if should_stop is not None else None)
        try:
            yield
        finally:
            with self._condition:
                self._total -= 1
                self._tenants[key] -= 1
                if not self._tenants[key]:
                    del self._tenants[key]
                self._condition.notify_all()


_limiters: dict[tuple[int, int], ConcurrencyLimiter] = {}
_limiters_lock = threading.Lock()


def _shared_limiter(settings: Settings) -> ConcurrencyLimiter:
    limits = settings.llm_global_max_concurrency, settings.llm_tenant_max_concurrency
    with _limiters_lock:
        if limits not in _limiters:
            _limiters[limits] = ConcurrencyLimiter(*limits)
        return _limiters[limits]


@dataclass(frozen=True)
class _Completion:
    content: str | None = field(repr=False)
    model: str
    finish_reason: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None
    reasoning_tokens: int | None = 0
    cached_tokens: int | None = 0

    @property
    def billable_output_tokens(self) -> int:
        # 部分兼容接口只在总量中计入思考 Token，已包含在输出中的部分不能重复计费。
        completion = _token_count(self.completion_tokens)
        if self.prompt_tokens is None or self.total_tokens is None:
            return completion
        return max(completion, self.total_tokens - self.prompt_tokens)


def _token_count(value: object) -> int:
    return value if type(value) is int and value >= 0 else 0


def _reject_constant(_: str) -> None:
    raise ValueError("非法 JSON 数值")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("JSON 数值超出范围")
    return number


def _schema_errors(model: type[BaseModel], exc: ValidationError) -> str:
    # loc 中的多余字段名、字典键以及自定义错误码都可能来自原文。
    fields = set()
    seen = set()

    def visit(annotation):
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            if annotation in seen:
                return
            seen.add(annotation)
            fields.update(annotation.model_fields)
            for model_field in annotation.model_fields.values():
                visit(model_field.annotation)
        else:
            for arg in get_args(annotation):
                visit(arg)

    visit(model)
    errors = exc.errors(include_input=False, include_context=False, include_url=False)
    summary = []
    for error in errors[:5]:
        path = ".".join(str(k) if isinstance(k, int) or k in fields else "*" for k in error["loc"])
        code = error["type"] if error["type"] in get_args(ErrorType) else "custom_error"
        summary.append(f"{path or '$'}:{code}")
    return ", ".join(summary)


def _parse(request: ModelRequest, result: _Completion, span: tracing.Span) -> BaseModel | None:
    if result.finish_reason == "length":
        raise ModelOutputError("模型输出达到长度上限")
    if result.finish_reason in ("content_filter", "tool_calls", "function_call"):
        raise ModelOutputError("模型未返回完整文本结果")
    if not isinstance(result.content, str):
        raise ModelOutputError("模型没有返回文本")
    if not request.json_mode and request.response_model is None:
        return None
    content = result.content
    stripped = content.strip()
    if stripped.startswith("```") and stripped.endswith("```"):
        language, newline, body = stripped[3:-3].partition("\n")
        if newline and language.strip().lower() in ("", "json"):
            content = body
    try:
        # 拒绝 Python 默认接受的 NaN / Infinity。结构化输出保留 Pydantic 的 JSON 类型语义。
        json.loads(content, parse_constant=_reject_constant, parse_float=_finite_float)
        if request.response_model is not None:
            return request.response_model.model_validate_json(content)
        return None
    except json.JSONDecodeError as exc:
        schema_errors = f"JSONDecodeError:line={exc.lineno},column={exc.colno}"
    except ValidationError as exc:
        schema_errors = _schema_errors(request.response_model, exc)
    except Exception:
        # 自定义 Pydantic 校验器也可能抛出带正文的运行时异常。
        schema_errors = None
    if schema_errors:
        span.set(schema_errors=schema_errors)
        logger.warning("模型输出校验失败 trace_id=%s %s", span.trace_id, schema_errors)
    # 在 except 块外抛出，避免原文留在异常链中。
    raise ModelOutputError("模型输出不符合 JSON 或指定结构")


class _GuardedClient:
    def __init__(
        self, settings: Settings, limiter: ConcurrencyLimiter | None, sleep: Callable[[float], None]
    ):
        self._settings = settings
        self._limiter = limiter or _shared_limiter(settings)
        self._sleep = sleep

    def _send(self, request: ModelRequest) -> _Completion:
        raise NotImplementedError

    def _usage(self, result: _Completion) -> ModelUsage:
        counts = (result.prompt_tokens, result.completion_tokens, result.total_tokens,
                  result.cached_tokens, result.reasoning_tokens)
        if any(n is not None and (type(n) is not int or n < 0) for n in counts):
            raise ModelOutputError("模型用量无效")
        prompt, completion, total, cached, reasoning = map(_token_count, counts)
        reasoning = reasoning or (result.billable_output_tokens - completion)
        try:
            cached_price = self._settings.llm_cached_input_price_cny_per_1m
            # 观测保留上游计数，计费时命中数最多按实际输入量计算。
            discounted = min(cached, prompt) if cached_price is not None else 0
            cost = (
                (prompt - discounted) * self._settings.llm_input_price_cny_per_1m
                + discounted * (cached_price or 0)
                + result.billable_output_tokens * self._settings.llm_output_price_cny_per_1m
            ) / 1_000_000
            # numeric(12,4) 落库时的溢出边界；此处保留所有小数位，批内先加总。
            if cost < Decimal("99999999.99995"):
                return ModelUsage(prompt, completion, total, cost, cached, reasoning, usage_known=None not in counts)
        except ArithmeticError:
            pass
        raise ModelOutputError("模型费用超出可记录范围")

    def call(self, request: ModelRequest) -> ModelResponse:
        with tracing.span("llm.call", purpose=request.purpose, retries=0, pii_redaction_count=0,
                          cached_tokens=0, reasoning_tokens=0) as span:
            try:
                return self._call(request, span)
            except ModelError as exc:
                tracing.log_sanitized_error(logger, "模型调用失败", span.trace_id, exc)
                raise

    def _call(self, request: ModelRequest, span: tracing.Span) -> ModelResponse:
        count = 0
        if request.sanitize_pii:
            system, system_count = redact_pii(request.system_prompt)
            user, user_count = redact_pii(request.user_prompt)
            request = replace(request, system_prompt=system, user_prompt=user)
            count = system_count + user_count
            span.set(pii_redaction_count=count)

        retries = 0
        while True:
            try:
                with self._limiter.acquire(request.tenant_id, should_stop=request.should_stop):
                    result = self._send(request)
                break
            except ModelTransientError:
                if retries >= self._settings.llm_max_retries:
                    raise
            # 退避期间让出两种额度。
            delay = 2**retries
            if request.should_stop is None:
                self._sleep(delay)
            else:
                for _ in range(delay * 4):
                    if request.should_stop():
                        raise CancelledError()
                    self._sleep(0.25)
            retries += 1
            span.set(retries=retries)

        usage = self._usage(result)
        span.set(
            prompt_tokens=usage.prompt_tokens, completion_tokens=usage.completion_tokens,
            total_tokens=usage.total_tokens, cost_cny=usage.cost_cny, usage_known=usage.usage_known,
            cached_tokens=usage.cached_tokens, reasoning_tokens=usage.reasoning_tokens,
        )
        try:
            parsed = _parse(request, result, span)
        except ModelOutputError as exc:
            exc.usage = usage
            exc.cost_cny = usage.cost_cny
            raise
        return ModelResponse(
            result.content, parsed, result.model, usage, result.finish_reason, count, retries
        )


class OpenAICompatibleModelClient(_GuardedClient):
    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.Client | None = None,
        limiter: ConcurrencyLimiter | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        key = (settings.llm_api_key or "").strip()
        if not key:
            raise ModelConfigError("缺少配置 LLM_API_KEY")
        super().__init__(settings, limiter, sleep)
        try:
            self._client = openai.OpenAI(
                api_key=key, base_url=settings.llm_base_url, timeout=settings.llm_timeout_seconds,
                max_retries=0, http_client=http_client,
            )
        except Exception:
            pass
        else:
            return
        raise ModelConfigError("模型客户端初始化失败")

    def close(self) -> None:
        self._client.close()

    def _send(self, request: ModelRequest) -> _Completion:
        content = request.user_prompt
        if request.images_base64:
            content = [{"type": "text", "text": request.user_prompt}]
            for mime, raw in request.images_base64:
                url = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
                content.append({"type": "image_url", "image_url": {"url": url}})
        options = {}
        if request.json_mode:
            options["response_format"] = {"type": "json_object"}
        if request.max_tokens is not None:
            options["max_tokens"] = request.max_tokens
        effort = request.reasoning_effort or self._settings.llm_reasoning_effort
        if effort is not None:
            options["reasoning_effort"] = effort
        if request.cache_key:
            if not isinstance(request.cache_key, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", request.cache_key):
                raise ModelConfigError("模型缓存标识无效")
            options["extra_headers"] = {"X-Prompt-Cache-Id": request.cache_key}
        try:
            raw = self._client.chat.completions.with_raw_response.create(
                model=self._settings.llm_model,
                messages=[
                    {"role": "system", "content": request.system_prompt},
                    {"role": "user", "content": content},
                ],
                temperature=request.temperature,
                **options,
            )
            reply = raw.parse()
            # 消息缺失时仍先提取上游用量，统一交给输出校验处理。
            choices = getattr(reply, "choices", None)
            choice = choices[0] if isinstance(choices, list) and choices else None
            message = getattr(choice, "message", None)
            # SDK 可能把布尔或数字字符串转成整数，必须以原始 JSON 为准。
            raw_usage = raw.http_response.json().get("usage")
            counts = raw_usage if isinstance(raw_usage, dict) else {}
            inputs = counts.get("prompt_tokens_details")
            outputs = counts.get("completion_tokens_details")

            def count(source, name, default=None):
                value = source.get(name, default) if isinstance(source, dict) else default
                return value if type(value) is int and value >= 0 else None

            return _Completion(
                getattr(message, "content", None), getattr(reply, "model", None) or self._settings.llm_model,
                getattr(choice, "finish_reason", None),
                count(counts, "prompt_tokens"), count(counts, "completion_tokens"), count(counts, "total_tokens"),
                reasoning_tokens=count(outputs, "reasoning_tokens", 0),
                cached_tokens=count(inputs, "cached_tokens", 0),
            )
        except openai.APIConnectionError:
            error = ModelTransientError("模型服务连接失败或超时")
        except openai.APIStatusError as exc:
            if exc.status_code in (408, 429) or 500 <= exc.status_code < 600:
                error = ModelTransientError("模型服务暂不可用")
            else:
                error = ModelPermanentError("模型服务拒绝请求")
        except (AttributeError, IndexError, TypeError, ValueError, openai.APIResponseValidationError):
            error = ModelOutputError("模型服务响应格式无效")
        except Exception:
            error = ModelPermanentError("模型请求失败")
        raise error


class FakeModelClient(_GuardedClient):
    """固定文本或接收已处理请求的回调。可注入用量以验证计费，默认零用量。"""

    def __init__(
        self,
        settings: Settings,
        content: str | Callable[[ModelRequest], str] = "{}",
        *,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cached_tokens: int = 0,
        reasoning_tokens: int = 0,
        finish_reason: str | None = "stop",
        limiter: ConcurrencyLimiter | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        super().__init__(settings, limiter, sleep)
        self._content = content
        self._finish_reason = finish_reason
        self._prompt_tokens = prompt_tokens
        self._completion_tokens = completion_tokens
        self._cached_tokens = cached_tokens
        self._reasoning_tokens = reasoning_tokens

    def _send(self, request: ModelRequest) -> _Completion:
        content = self._content
        if callable(content):
            try:
                content = content(request)
            except ModelTransientError:
                error = ModelTransientError("模拟模型服务暂不可用")
            except Exception:
                error = ModelPermanentError("模拟模型调用失败")
            else:
                error = None
            if error is not None:
                raise error
        return _Completion(
            content, "fake", self._finish_reason, self._prompt_tokens, self._completion_tokens,
            self._prompt_tokens + self._completion_tokens,
            cached_tokens=self._cached_tokens, reasoning_tokens=self._reasoning_tokens,
        )


class EmbeddingClient(Protocol):
    model_name: str

    def embed(self, texts: list[str], *, tenant_id: str | UUID) -> list[list[float]]: ...


class OpenAICompatibleEmbeddingClient:
    def __init__(self, settings: Settings, *, http_client: httpx.Client | None = None):
        key = (settings.embedding_api_key or "").strip()
        self.model_name = settings.embedding_model.strip()
        if not key or not self.model_name or not settings.embedding_base_url.strip():
            raise ModelConfigError("向量服务配置不完整")
        self._limiter = _shared_limiter(settings)
        try:
            self._client = openai.OpenAI(
                api_key=key, base_url=settings.embedding_base_url,
                timeout=settings.embedding_timeout_seconds, max_retries=0, http_client=http_client,
            )
        except Exception:
            pass
        else:
            return
        raise ModelConfigError("向量客户端初始化失败")

    def close(self) -> None:
        self._client.close()

    def embed(self, texts: list[str], *, tenant_id: str | UUID,
              should_stop: Callable[[], bool] | None = None) -> list[list[float]]:
        result = []
        for start in range(0, len(texts), 10):
            batch = [redact_pii(t)[0] for t in texts[start:start + 10]]
            with self._limiter.acquire(tenant_id, should_stop=should_stop):
                data = self._send(batch)
            if should_stop is not None and should_stop():
                raise CancelledError()
            try:
                rows = sorted(data, key=lambda r: r.index)
                if [r.index for r in rows] != list(range(len(batch))):
                    raise ValueError
                for row in rows:
                    v = row.embedding
                    if not v or (result and len(v) != len(result[0])) or any(
                        type(x) not in (int, float) or not math.isfinite(x) for x in v
                    ):
                        raise ValueError
                    result.append(list(map(float, v)))
            except (TypeError, ValueError, AttributeError, OverflowError):
                pass
            else:
                continue
            raise ModelOutputError("向量数量、维度或数值无效")
        return result

    def _send(self, batch):
        try:
            return self._client.embeddings.create(
                model=self.model_name, input=batch, encoding_format="float"
            ).data
        except openai.APIConnectionError:
            error = ModelTransientError("向量服务连接失败或超时")
        except openai.APIStatusError as exc:
            if exc.status_code in (408, 429) or 500 <= exc.status_code < 600:
                error = ModelTransientError("向量服务暂不可用")
            else:
                error = ModelPermanentError("向量服务拒绝请求")
        except (AttributeError, IndexError, TypeError, ValueError, openai.APIResponseValidationError):
            error = ModelOutputError("向量服务响应格式无效")
        except Exception:
            error = ModelPermanentError("向量请求失败")
        raise error


def embed_texts(client: EmbeddingClient, texts: list[str], *, tenant_id: str | UUID,
                should_stop: Callable[[], bool] | None = None) -> list[list[float]]:
    # 仅内置远程客户端在方法内部排队、分批。保留外部适配器原有的调用约定。
    if isinstance(client, OpenAICompatibleEmbeddingClient):
        return client.embed(texts, tenant_id=tenant_id, should_stop=should_stop)
    if should_stop is not None and should_stop():
        raise CancelledError()
    return client.embed(texts, tenant_id=tenant_id)


class FakeEmbeddingClient:
    model_name = "fake-sha256-v1"

    def embed(self, texts: list[str], *, tenant_id: str | UUID) -> list[list[float]]:
        vectors = []
        for text in texts:
            values = [x - 127.5 for x in hashlib.sha256(text.encode()).digest()]
            norm = math.hypot(*values)
            vectors.append([x / norm for x in values])
        return vectors
