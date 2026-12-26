"""调用追踪（Span）骨架。

每个 Span 记一件事花了多久、成没成功：一次 HTTP 请求、一次数据库事务，后面还有每次模型调用。
同一个请求里的 Span 共用一个 trace_id，靠 parent_span_id 串成树，出问题时能顺着查到是哪一步慢或错。

现在只把 Span 写成一行 JSON 日志（logger 名 bid_precheck.trace）。字段名沿用 OpenTelemetry 的叫法，
以后要接专门的追踪系统时，只换输出这一层。

不记个人信息：属性里只放编号（tenant_id、user_id、project_id），不放姓名、邮箱、手机号和文件内容。
"""

import json
import logging
import secrets
import sys
import time
import traceback
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator

logger = logging.getLogger("bid_precheck.trace")


def setup_trace_logging() -> None:
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)


def log_sanitized_error(target_logger: logging.Logger, label: str, trace_id: str, exc: BaseException) -> None:
    """只记代码文件名、行号、函数名和异常类名，不记异常消息、绝对路径、源码和局部变量。"""
    frames = [
        (Path(frame.f_code.co_filename).name, line, frame.f_code.co_name, "")
        for frame, line in traceback.walk_tb(exc.__traceback__)
    ]
    target_logger.error(
        "%s trace_id=%s %s\n%s",
        label,
        trace_id,
        type(exc).__name__,
        "".join(traceback.format_list(frames)),
    )

_current: ContextVar["Span | None"] = ContextVar("bid_precheck_current_span", default=None)


@dataclass
class Span:
    name: str
    trace_id: str
    span_id: str
    parent_span_id: str | None
    attributes: dict[str, Any] = field(default_factory=dict)

    def set(self, **attrs: Any) -> None:
        self.attributes.update(attrs)


def current_span() -> Span | None:
    return _current.get()


@contextmanager
def span(name: str, **attrs: Any) -> Iterator[Span]:
    parent = _current.get()
    s = Span(
        name=name,
        trace_id=parent.trace_id if parent else secrets.token_hex(16),
        span_id=secrets.token_hex(8),
        parent_span_id=parent.span_id if parent else None,
        attributes=dict(attrs),
    )
    token = _current.set(s)
    started_at = datetime.now(UTC)
    t0 = time.perf_counter()
    status, error = "ok", None
    try:
        yield s
    except BaseException as e:
        status, error = "error", type(e).__name__
        raise
    finally:
        _current.reset(token)
        record = {
            "name": s.name,
            "trace_id": s.trace_id,
            "span_id": s.span_id,
            "parent_span_id": s.parent_span_id,
            "start_time": started_at.isoformat(),
            "duration_ms": round((time.perf_counter() - t0) * 1000, 2),
            "status": status,
            "error": error,
            "attributes": {k: str(v) if not isinstance(v, (int, float, bool)) else v for k, v in s.attributes.items()},
        }
        logger.info(json.dumps(record, ensure_ascii=False))
