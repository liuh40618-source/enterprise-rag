"""可观测性基础设施：request_id 上下文 + 进程内指标。

设计取舍：
- 不引入 OpenTelemetry / prometheus_client 依赖。现阶段用标准库做轻量实现，
  够用且零供应链风险。要接 Prometheus 时 /metrics 的格式已经兼容。
- 指标是进程内的，多 worker 各自一份。真要集群聚合时换成 Redis 或 Pushgateway，
  接口不变。
- request_id 用 contextvars，异步任务里也能拿到，不会串号。
"""

from __future__ import annotations

import contextvars
import logging
import re
import threading
import time
from collections import defaultdict
from typing import Any

logger = logging.getLogger(__name__)

_request_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "request_id", default="-"
)
_tenant_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "tenant_id", default="-"
)


def current_request_id() -> str:
    return _request_id.get()


def current_tenant() -> str:
    return _tenant_id.get()


def set_context(request_id: str, tenant_id: str = "-") -> contextvars.Token:
    """设置上下文，返回 token 供 finally 里 reset。"""
    return _request_id.set(request_id)


def reset_context(token: contextvars.Token) -> None:
    _request_id.reset(token)


class RequestIdFilter(logging.Filter):
    """把 request_id 注入每条日志，无需改业务里的 logger 调用。"""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = current_request_id()   # type: ignore[attr-defined]
        return True


def install_request_id_factory() -> None:
    """给所有 LogRecord 预置 request_id 字段。

    Logger 上的 Filter 只对「由该 logger 直接创建的记录」生效；子 logger 的记录
    传播到 root handler 时不会经过 root logger 的 Filter。一旦格式化字符串里写了
    %(request_id)s，缺少字段就会抛 ValueError。这里在记录创建阶段兜底，任何
    logger / handler 组合都不会再因缺字段而格式化失败。
    """
    previous = logging.getLogRecordFactory()
    if getattr(previous, "_rag_request_id_factory", False):
        return

    def _factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        record.request_id = current_request_id()  # type: ignore[attr-defined]
        return record

    _factory._rag_request_id_factory = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(_factory)  # type: ignore[arg-type]


# ---------------------------------------------------------------- 指标

class Metrics:
    """极简进程内指标：计数器 + 直方图（只存 count/sum/max，够算均值）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[tuple[str, tuple[tuple[str, str], ...]], int] = defaultdict(int)
        self._durations: dict[tuple[str, tuple[tuple[str, str], ...]], list[float]] = defaultdict(list)
        self._gauges: dict[str, float] = {}

    @staticmethod
    def _labels(labels: dict[str, str] | None) -> tuple[tuple[str, str], ...]:
        return tuple(sorted((labels or {}).items()))

    def inc(self, name: str, value: int = 1, labels: dict[str, str] | None = None) -> None:
        with self._lock:
            self._counters[(name, self._labels(labels))] += value

    def observe(self, name: str, seconds: float, labels: dict[str, str] | None = None) -> None:
        with self._lock:
            bucket = self._durations[(name, self._labels(labels))]
            bucket.append(seconds)
            # 只留最近 1000 个样本，防止长跑进程内存无限涨
            if len(bucket) > 1000:
                del bucket[:-1000]

    def gauge(self, name: str, value: float) -> None:
        with self._lock:
            self._gauges[name] = value

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            counters = {}
            for (name, labels), val in self._counters.items():
                key = _format_key(name, labels)
                counters[key] = val
            durations = {}
            for (name, labels), vals in self._durations.items():
                key = _format_key(name, labels)
                durations[key] = {
                    "count": len(vals),
                    "avg_ms": round(sum(vals) / len(vals) * 1000, 2) if vals else 0,
                    "max_ms": round(max(vals) * 1000, 2) if vals else 0,
                }
            return {
                "counters": counters,
                "durations": durations,
                "gauges": dict(self._gauges),
            }

    def prometheus(self) -> str:
        """输出 Prometheus 文本格式，便于直接接采集。"""
        snap = self.snapshot()
        lines: list[str] = []
        for key, val in snap["counters"].items():
            lines.append(f"{_prom_name(key)} {val}")
        for key, stat in snap["durations"].items():
            base = _prom_name(key)
            lines.append(f"{base}_count {stat['count']}")
            lines.append(f"{base}_avg_ms {stat['avg_ms']}")
            lines.append(f"{base}_max_ms {stat['max_ms']}")
        for key, val in snap["gauges"].items():
            lines.append(f"{_prom_name(key)} {val}")
        return "\n".join(lines) + "\n"


def _format_key(name: str, labels: tuple[tuple[str, str], ...]) -> str:
    if not labels:
        return name
    return name + "{" + ",".join(f'{k}="{v}"' for k, v in labels) + "}"


def _prom_name(key: str) -> str:
    """把 name{label="v"} 转成 Prometheus 合法的指标名+标签。"""
    m = re.match(r"^([^{]+)\{(.*)\}$", key)
    if not m:
        return key.replace(".", "_").replace("-", "_")
    name = m.group(1).replace(".", "_").replace("-", "_")
    labels = m.group(2)
    for label_value in re.findall(r'="([^"]*)"', labels):
        labels = labels.replace(label_value, re.sub(r"[^a-zA-Z0-9_]", "_", label_value))
    return f"{name}{{{labels}}}"


metrics = Metrics()


class Timer:
    """上下文管理器，自动记录耗时。"""

    def __init__(self, name: str, labels: dict[str, str] | None = None) -> None:
        self.name = name
        self.labels = labels
        self._started = 0.0

    def __enter__(self) -> "Timer":
        self._started = time.perf_counter()
        return self

    def __exit__(self, *_: Any) -> None:
        metrics.observe(self.name, time.perf_counter() - self._started, self.labels)
