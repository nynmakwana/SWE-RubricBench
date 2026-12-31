from __future__ import annotations

import os
import random
import time
from dataclasses import dataclass, field
from typing import Callable


def default_clock() -> float:
    return time.time()


def default_jitter(upper_bound: float) -> float:
    if upper_bound <= 0:
        return 0.0
    return random.uniform(0.0, upper_bound)


@dataclass
class Settings:
    db_path: str = field(
        default_factory=lambda: os.environ.get("LEDGERFLOW_DB_PATH", ":memory:")
    )
    cache_ttl_seconds: float = field(
        default_factory=lambda: float(os.environ.get("LEDGERFLOW_CACHE_TTL", "60.0"))
    )
    cursor_secret: str = field(
        default_factory=lambda: os.environ.get(
            "LEDGERFLOW_CURSOR_SECRET", "ledgerflow-dev-cursor-secret-change-me"
        )
    )
    base_backoff_seconds: float = field(
        default_factory=lambda: float(os.environ.get("LEDGERFLOW_BASE_BACKOFF", "1.0"))
    )
    max_backoff_seconds: float = field(
        default_factory=lambda: float(os.environ.get("LEDGERFLOW_MAX_BACKOFF", "300.0"))
    )
    max_delivery_attempts: int = field(
        default_factory=lambda: int(os.environ.get("LEDGERFLOW_MAX_ATTEMPTS", "5"))
    )
    lease_duration_seconds: float = field(
        default_factory=lambda: float(os.environ.get("LEDGERFLOW_LEASE_SECONDS", "30.0"))
    )
    idempotency_lease_seconds: float = field(
        default_factory=lambda: float(
            os.environ.get("LEDGERFLOW_IDEMPOTENCY_LEASE_SECONDS", "30.0")
        )
    )
    http_timeout_seconds: float = field(
        default_factory=lambda: float(os.environ.get("LEDGERFLOW_HTTP_TIMEOUT", "5.0"))
    )
    clock: Callable[[], float] = default_clock
    jitter: Callable[[float], float] = default_jitter
