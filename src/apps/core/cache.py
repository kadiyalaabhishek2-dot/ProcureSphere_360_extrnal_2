"""Resilient cache backends and helpers for ProcureSphere 360."""

import logging
import os
import sys

from django.core.cache import cache
from django.core.cache.backends.redis import RedisCache

logger = logging.getLogger(__name__)


def is_test_runtime() -> bool:
    return (
        os.environ.get("PROCURESPHERE_TESTING") == "1"
        or "pytest" in sys.modules
        or any("pytest" in arg for arg in sys.argv)
    )


def cached_compute(cache_key: str, ttl_seconds: int, compute_fn):
    """Cache read-only computations in Redis outside test runs."""
    if is_test_runtime():
        return compute_fn()
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    result = compute_fn()
    cache.set(cache_key, result, ttl_seconds)
    return result


class SafeRedisCache(RedisCache):
    """Redis cache backend that degrades gracefully instead of crashing requests on Redis errors."""

    def _safe_call(self, fn, *args, default=None, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            logger.warning("Redis cache operation failed (%s): %s", type(exc).__name__, exc)
            return default

    def get(self, key, default=None, version=None):
        sentinel = object()
        res = self._safe_call(super().get, key, default=sentinel, version=version)
        return default if res is sentinel or res is None else res

    def set(self, key, value, timeout=None, version=None):
        return self._safe_call(super().set, key, value, timeout=timeout, version=version)

    def add(self, key, value, timeout=None, version=None):
        return self._safe_call(
            super().add, key, value, timeout=timeout, version=version, default=False
        )

    def delete(self, key, version=None):
        return self._safe_call(super().delete, key, version=version, default=False)

    def touch(self, key, timeout=None, version=None):
        return self._safe_call(super().touch, key, timeout=timeout, version=version, default=False)

    def get_many(self, keys, version=None):
        return self._safe_call(super().get_many, keys, version=version, default={})

    def set_many(self, data, timeout=None, version=None):
        return self._safe_call(super().set_many, data, timeout=timeout, version=version, default=[])

    def delete_many(self, keys, version=None):
        return self._safe_call(super().delete_many, keys, version=version)

    def incr(self, key, delta=1, version=None):
        return self._safe_call(super().incr, key, delta=delta, version=version)

    def decr(self, key, delta=1, version=None):
        return self._safe_call(super().decr, key, delta=delta, version=version)

    def has_key(self, key, version=None):
        return bool(self._safe_call(super().has_key, key, version=version, default=False))

    def clear(self):
        return self._safe_call(super().clear, default=False)
