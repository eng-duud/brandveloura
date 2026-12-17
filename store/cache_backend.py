import logging
import threading
import time
from urllib.parse import urlparse

from django.conf import settings as django_settings
from django.core.cache import caches
from django.core.cache.backends.redis import RedisCache

try:
    from redis.exceptions import RedisError
except ImportError:  # pragma: no cover - fallback when redis-py is absent
    class RedisError(Exception):
        pass


logger = logging.getLogger('store.cache')

_METRICS_LOCK = threading.Lock()
_METRICS = {}
_LAST_ERROR_LOG_TS = {}
_ERROR_LOG_COOLDOWN_SEC = 60.0
_HANDLED_ERRORS = (RedisError, OSError, TimeoutError, ConnectionError)

# Circuit Breaker configuration (thread-safe, shared per cache bucket within worker process)
_CB_LOCK = threading.Lock()
_CB_STATE = {}
_CB_FAILURE_THRESHOLD = 2
_CB_COOLDOWN_SEC = 20.0
_THREAD_LOCAL = threading.local()


def _record_metric(bucket, key, amount=1):
    with _METRICS_LOCK:
        entry = _METRICS.setdefault(
            bucket,
            {
                'hits': 0,
                'misses': 0,
                'sets': 0,
                'deletes': 0,
                'errors': 0,
                'circuit_opens': 0,
                'short_circuits': 0,
            },
        )
        entry[key] = entry.get(key, 0) + amount


def _cb_is_open(bucket):
    now = time.monotonic()
    with _CB_LOCK:
        state = _CB_STATE.get(bucket)
        if not state:
            return False
        if state['open_until'] > now:
            return True
        if state['open_until'] > 0.0 and state['half_open_probe']:
            return True
        return False


def _cb_allow_request(bucket):
    now = time.monotonic()
    with _CB_LOCK:
        state = _CB_STATE.get(bucket)
        if not state or state['open_until'] <= 0.0:
            return True
        if now < state['open_until']:
            return False
        if state['half_open_probe']:
            return False
        # Half-open: allow exactly one probe request through to test Redis recovery
        state['half_open_probe'] = True
        return True


def _cb_record_success(bucket):
    with _CB_LOCK:
        state = _CB_STATE.get(bucket)
        if state:
            state['consecutive_failures'] = 0
            state['open_until'] = 0.0
            state['half_open_probe'] = False


def _cb_record_failure(bucket):
    tripped = False
    with _CB_LOCK:
        state = _CB_STATE.setdefault(
            bucket,
            {'consecutive_failures': 0, 'open_until': 0.0, 'half_open_probe': False},
        )
        was_half_open = state['half_open_probe']
        state['half_open_probe'] = False
        state['consecutive_failures'] += 1
        if was_half_open or state['consecutive_failures'] >= _CB_FAILURE_THRESHOLD:
            state['open_until'] = time.monotonic() + _CB_COOLDOWN_SEC
            tripped = True
    if tripped:
        _record_metric(bucket, 'circuit_opens')
        logger.warning(
            "[REDIS_CIRCUIT_OPEN] cache_bucket=%s cooldown_sec=%.1f — short-circuiting Redis calls to protect worker threads.",
            bucket,
            _CB_COOLDOWN_SEC,
        )


def get_circuit_breaker_state(bucket=None):
    """Return a thread-safe snapshot of circuit breaker status."""
    now = time.monotonic()
    with _CB_LOCK:
        if bucket is not None:
            st = _CB_STATE.get(bucket)
            if not st:
                return {'state': 'closed', 'consecutive_failures': 0, 'cooldown_remaining_sec': 0.0}
            remaining = max(0.0, st['open_until'] - now)
            cb_state = 'open' if remaining > 0 else ('half_open' if st['half_open_probe'] else 'closed')
            return {
                'state': cb_state,
                'consecutive_failures': st['consecutive_failures'],
                'cooldown_remaining_sec': round(remaining, 2),
            }
        out = {}
        for b, st in _CB_STATE.items():
            remaining = max(0.0, st['open_until'] - now)
            cb_state = 'open' if remaining > 0 else ('half_open' if st['half_open_probe'] else 'closed')
            out[b] = {
                'state': cb_state,
                'consecutive_failures': st['consecutive_failures'],
                'cooldown_remaining_sec': round(remaining, 2),
            }
        return out


def reset_circuit_breakers():
    """Reset in-process circuit breaker state (intended for isolated unit tests)."""
    with _CB_LOCK:
        _CB_STATE.clear()
    _THREAD_LOCAL.last_op_failed = False


def _log_degraded_once(bucket, operation, exc):
    now = time.monotonic()
    should_log = False
    with _METRICS_LOCK:
        last = _LAST_ERROR_LOG_TS.get(bucket, 0.0)
        if now - last >= _ERROR_LOG_COOLDOWN_SEC:
            _LAST_ERROR_LOG_TS[bucket] = now
            should_log = True
    if should_log:
        # Never log raw exception details that might leak connection URLs or passwords.
        logger.warning(
            "[REDIS_FALLBACK] cache_bucket=%s operation=%s exc_type=%s — degrading gracefully to database fallback.",
            bucket,
            operation,
            type(exc).__name__,
        )


def get_backend_metrics():
    """Return a thread-safe snapshot of in-process cache backend counters."""
    with _METRICS_LOCK:
        return {k: dict(v) for k, v in _METRICS.items()}


def reset_backend_metrics():
    """Reset in-process counters and circuit breakers (intended for isolated benchmarks and tests)."""
    with _METRICS_LOCK:
        _METRICS.clear()
    reset_circuit_breakers()


class ResilientRedisCache(RedisCache):
    """Django built-in RedisCache hardened with circuit breaker, graceful failover, metrics, and scoped clear()."""

    def _bucket(self):
        return self.key_prefix or 'default'

    @property
    def last_op_failed(self):
        return bool(getattr(_THREAD_LOCAL, 'last_op_failed', False))

    def is_circuit_open(self):
        return _cb_is_open(self._bucket())

    def _begin_op(self):
        _THREAD_LOCAL.last_op_failed = False
        bucket = self._bucket()
        if not _cb_allow_request(bucket):
            _THREAD_LOCAL.last_op_failed = True
            _record_metric(bucket, 'short_circuits')
            return False
        return True

    def _succeed(self):
        _THREAD_LOCAL.last_op_failed = False
        _cb_record_success(self._bucket())

    def _fail(self, operation, exc, fallback=None):
        bucket = self._bucket()
        _THREAD_LOCAL.last_op_failed = True
        _record_metric(bucket, 'errors')
        _cb_record_failure(bucket)
        _log_degraded_once(bucket, operation, exc)
        return fallback

    def add(self, key, value, timeout=None, version=None):
        bucket = self._bucket()
        if not self._begin_op():
            return False
        try:
            kwargs = {'version': version}
            if timeout is not None:
                kwargs['timeout'] = timeout
            added = super().add(key, value, **kwargs)
            self._succeed()
            if added:
                _record_metric(bucket, 'sets')
            return added
        except _HANDLED_ERRORS as exc:
            return self._fail('add', exc, fallback=False)

    def get(self, key, default=None, version=None):
        bucket = self._bucket()
        if not self._begin_op():
            return default
        sentinel = object()
        try:
            val = super().get(key, default=sentinel, version=version)
            self._succeed()
            if val is sentinel:
                _record_metric(bucket, 'misses')
                return default
            _record_metric(bucket, 'hits')
            return val
        except _HANDLED_ERRORS as exc:
            return self._fail('get', exc, fallback=default)

    def set(self, key, value, timeout=None, version=None):
        bucket = self._bucket()
        if not self._begin_op():
            return
        try:
            kwargs = {'version': version}
            if timeout is not None:
                kwargs['timeout'] = timeout
            super().set(key, value, **kwargs)
            self._succeed()
            _record_metric(bucket, 'sets')
        except _HANDLED_ERRORS as exc:
            self._fail('set', exc)

    def touch(self, key, timeout=None, version=None):
        if not self._begin_op():
            return False
        try:
            kwargs = {'version': version}
            if timeout is not None:
                kwargs['timeout'] = timeout
            res = super().touch(key, **kwargs)
            self._succeed()
            return res
        except _HANDLED_ERRORS as exc:
            return self._fail('touch', exc, fallback=False)

    def delete(self, key, version=None):
        bucket = self._bucket()
        if not self._begin_op():
            return False
        try:
            deleted = super().delete(key, version=version)
            self._succeed()
            _record_metric(bucket, 'deletes')
            return deleted
        except _HANDLED_ERRORS as exc:
            return self._fail('delete', exc, fallback=False)

    def get_many(self, keys, version=None):
        bucket = self._bucket()
        key_list = list(keys)
        if not key_list:
            return {}
        if not self._begin_op():
            return {}
        try:
            res = super().get_many(key_list, version=version)
            self._succeed()
            hits = len(res)
            misses = max(0, len(key_list) - hits)
            if hits:
                _record_metric(bucket, 'hits', hits)
            if misses:
                _record_metric(bucket, 'misses', misses)
            return res
        except _HANDLED_ERRORS as exc:
            return self._fail('get_many', exc, fallback={})

    def has_key(self, key, version=None):
        if not self._begin_op():
            return False
        try:
            res = super().has_key(key, version=version)
            self._succeed()
            return res
        except _HANDLED_ERRORS as exc:
            return self._fail('has_key', exc, fallback=False)

    def incr(self, key, delta=1, version=None):
        if not self._begin_op():
            return None
        try:
            res = super().incr(key, delta=delta, version=version)
            self._succeed()
            return res
        except ValueError:
            self._succeed()
            raise
        except _HANDLED_ERRORS as exc:
            return self._fail('incr', exc, fallback=None)

    def set_many(self, data, timeout=None, version=None):
        bucket = self._bucket()
        if not self._begin_op():
            return list(data.keys())
        try:
            kwargs = {'version': version}
            if timeout is not None:
                kwargs['timeout'] = timeout
            failed = super().set_many(data, **kwargs)
            self._succeed()
            _record_metric(bucket, 'sets', len(data))
            return failed
        except _HANDLED_ERRORS as exc:
            self._fail('set_many', exc)
            return list(data.keys())

    def delete_many(self, keys, version=None):
        bucket = self._bucket()
        key_list = list(keys)
        if not key_list:
            return
        if not self._begin_op():
            return
        try:
            super().delete_many(key_list, version=version)
            self._succeed()
            _record_metric(bucket, 'deletes', len(key_list))
        except _HANDLED_ERRORS as exc:
            self._fail('delete_many', exc)

    def clear(self):
        """Scope clear() to this alias's key_prefix via non-blocking SCAN so sessions are never wiped."""
        bucket = self._bucket()
        if not self._begin_op():
            return False
        try:
            if not self.key_prefix:
                res = super().clear()
                self._succeed()
                return res
            client = self._cache.get_client(None, write=True)
            pattern = f"{self.key_prefix}:*"
            batch = []
            for k in client.scan_iter(match=pattern, count=200):
                batch.append(k)
                if len(batch) >= 200:
                    try:
                        client.unlink(*batch)
                    except Exception:
                        client.delete(*batch)
                    batch.clear()
            if batch:
                try:
                    client.unlink(*batch)
                except Exception:
                    client.delete(*batch)
            self._succeed()
            _record_metric(bucket, 'deletes')
            return True
        except _HANDLED_ERRORS as exc:
            return self._fail('clear', exc, fallback=False)


def inspect_redis_health(alias='default'):
    """Safely check configured cache backend and Redis telemetry without exposing URLs or secrets."""
    cfg = django_settings.CACHES.get(alias, {})
    location = str(cfg.get('LOCATION', '') or '')
    parsed_scheme = urlparse(location).scheme if '://' in location else 'local'
    tls_enabled = parsed_scheme == 'rediss'

    result = {
        'alias': alias,
        'backend': cfg.get('BACKEND', 'unknown'),
        'key_prefix': cfg.get('KEY_PREFIX', ''),
        'version': cfg.get('VERSION', 1),
        'timeout': cfg.get('TIMEOUT', 300),
        'transport': parsed_scheme,
        'tls_enabled': tls_enabled,
        'reachable': False,
        'ping_ms': None,
        'redis_version': None,
        'used_memory_human': None,
        'maxmemory_human': None,
        'maxmemory_policy': None,
        'connected_clients': None,
        'keyspace_hits': None,
        'keyspace_misses': None,
        'redis_hit_ratio': None,
        'in_process_metrics': get_backend_metrics().get(cfg.get('KEY_PREFIX') or alias, {}),
        'circuit_breaker': get_circuit_breaker_state(cfg.get('KEY_PREFIX') or alias),
    }

    backend_obj = caches[alias]
    if not hasattr(backend_obj, '_cache') or not hasattr(backend_obj._cache, 'get_client'):
        # LocMemCache or non-Redis backend
        t0 = time.perf_counter()
        smoke_key = 'bv_health_smoke'
        backend_obj.set(smoke_key, 'ok', timeout=5)
        ok = backend_obj.get(smoke_key) == 'ok'
        backend_obj.delete(smoke_key)
        result['reachable'] = ok
        result['ping_ms'] = round((time.perf_counter() - t0) * 1000, 3)
        return result

    try:
        client = backend_obj._cache.get_client(None, write=False)
        t0 = time.perf_counter()
        pong = bool(client.ping())
        result['ping_ms'] = round((time.perf_counter() - t0) * 1000, 3)
        result['reachable'] = pong
        if pong:
            info = client.info()
            hits = int(info.get('keyspace_hits', 0) or 0)
            misses = int(info.get('keyspace_misses', 0) or 0)
            total_ops = hits + misses
            result.update({
                'redis_version': info.get('redis_version'),
                'used_memory_human': info.get('used_memory_human'),
                'maxmemory_human': info.get('maxmemory_human'),
                'maxmemory_policy': info.get('maxmemory_policy'),
                'connected_clients': info.get('connected_clients'),
                'keyspace_hits': hits,
                'keyspace_misses': misses,
                'redis_hit_ratio': round((hits / total_ops) * 100, 2) if total_ops else None,
            })
    except _HANDLED_ERRORS as exc:
        result['error_type'] = type(exc).__name__
    return result
