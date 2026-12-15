"""轻量限流：令牌桶，按客户端 IP + 路由分组。

为什么不用 slowapi/redis：
- 进程内实现零依赖，单机部署够用
- 接口预留了 backend 抽象，多副本时换成 Redis 不改调用方
- 只保护昂贵/危险操作（写入、问答），不对静态资源限流

默认规则：
- 写接口（POST/PUT/PATCH/DELETE）：每 IP 60 次/分钟
- 问答接口（/query/ask）：每 IP 20 次/分钟（会花 LLM 钱）
- 登录：每 IP 10 次/分钟（防爆破）
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any

from ..config import settings


@dataclass
class Bucket:
    tokens: float
    last_refill: float


class TokenBucketLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[str, Bucket] = {}
        self._rules: list[tuple[str, int, float]] = []   # (path prefix, capacity, refill/s)
        self._buckets_cleared = 0

    def configure(self, rules: list[tuple[str, int, float]]) -> None:
        self._rules = rules

    def _match(self, path: str) -> tuple[int, float] | None:
        for prefix, capacity, refill in self._rules:
            if path.startswith(prefix):
                return capacity, refill
        return None

    def check(self, key: str, path: str, cost: int = 1) -> tuple[bool, dict[str, Any]]:
        """返回 (是否允许, 响应头信息)。调试模式下永远允许。"""
        if settings.security_dev_mode:
            return True, {}

        rule = self._match(path)
        if rule is None:
            return True, {}
        capacity, refill = rule
        now = time.monotonic()
        bucket_key = f"{key}:{path}"

        with self._lock:
            # 防止 map 无限增长：定期清理长时间不用的桶
            if len(self._buckets) > 10000:
                self._buckets = {
                    k: v for k, v in self._buckets.items()
                    if now - v.last_refill < 300
                }
                self._buckets_cleared += 1

            bucket = self._buckets.get(bucket_key)
            if bucket is None:
                bucket = Bucket(tokens=float(capacity), last_refill=now)
                self._buckets[bucket_key] = bucket

            elapsed = max(0.0, now - bucket.last_refill)
            bucket.tokens = min(float(capacity), bucket.tokens + elapsed * refill)
            bucket.last_refill = now

            allowed = bucket.tokens >= cost
            if allowed:
                bucket.tokens -= cost

            reset_seconds = (
                int(max(0, (capacity - bucket.tokens) / refill)) if refill > 0 else 0
            )
            info = {
                "X-RateLimit-Limit": str(capacity),
                "X-RateLimit-Remaining": str(int(bucket.tokens)),
                "X-RateLimit-Reset": str(reset_seconds),
            }
            return allowed, info

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


limiter = TokenBucketLimiter()
limiter.configure([
    ("/api/v1/admin/login", 10, 10 / 60),       # 10 次/分钟
    ("/api/v1/query/ask", 20, 20 / 60),         # 20 次/分钟
    ("/api/v1/query", 60, 1.0),                 # 检索 60 次/分钟
    ("/api/v1/documents/upload", 20, 20 / 60),
    ("/api/v1/", 60, 1.0),                      # 其他 API 60 次/分钟
])
