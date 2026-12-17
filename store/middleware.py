import logging
import os
import time

from django.conf import settings
from django.contrib.auth import logout as auth_logout
from django.db import connection

logger = logging.getLogger('store.performance')


class StaffSessionTimeoutMiddleware:
    """
    تطبيق مهلة أمان صارمة لجلسات المشرفين ومدراء النظام (خمول 30 دقيقة / حد أقصى 8 ساعات)
    بدلاً من الجلسة السنوية المخصصة للعملاء العاديين، وفق OWASP ASVS V3.3.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, 'user', None)
        if user is not None and user.is_authenticated and (user.is_staff or user.is_superuser):
            idle_timeout = int(getattr(settings, 'ADMIN_SESSION_IDLE_TIMEOUT', 30 * 60))
            max_age = int(getattr(settings, 'ADMIN_SESSION_MAX_AGE', 8 * 60 * 60))
            now = int(time.time())

            started_at = request.session.get('_staff_session_started_at')
            last_activity = request.session.get('_staff_session_last_activity')

            is_expired = False
            if last_activity is not None and (now - int(last_activity)) > idle_timeout:
                is_expired = True
            elif started_at is not None and (now - int(started_at)) > max_age:
                is_expired = True

            if is_expired:
                auth_logout(request)
            else:
                if started_at is None:
                    request.session['_staff_session_started_at'] = now
                    request.session['_staff_session_last_activity'] = now
                    request.session.set_expiry(min(idle_timeout, max_age))
                else:
                    remaining_abs = max(1, max_age - (now - int(started_at)))
                    effective_expiry = min(idle_timeout, remaining_abs)
                    if last_activity is None or (now - int(last_activity)) >= 60:
                        request.session['_staff_session_last_activity'] = now
                        request.session.set_expiry(effective_expiry)
                    elif request.session.get_expiry_age() > effective_expiry:
                        request.session.set_expiry(effective_expiry)

        return self.get_response(request)


class PerformanceAndObservabilityMiddleware:
    """Lightweight latency & slow-query logger with zero secret/PII exposure."""

    def __init__(self, get_response):
        self.get_response = get_response
        try:
            self.slow_ms = int(os.getenv('SLOW_REQUEST_THRESHOLD_MS', '500'))
        except (ValueError, TypeError):
            self.slow_ms = 500

    def __call__(self, request):
        path = request.path or '/'
        if path.startswith('/static/') or path in ('/health/', '/healthz/', '/sw.js'):
            return self.get_response(request)

        start = time.perf_counter()
        q_before = len(connection.queries) if settings.DEBUG else 0

        response = self.get_response(request)

        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        if duration_ms >= self.slow_ms and not getattr(settings, 'RUNNING_TESTS', False):
            q_count = (len(connection.queries) - q_before) if settings.DEBUG else None
            logger.warning(
                "[SLOW_REQUEST] method=%s path=%s status=%s duration_ms=%.2f db_queries=%s htmx=%s",
                request.method,
                path[:120],
                getattr(response, 'status_code', '-'),
                duration_ms,
                q_count if q_count is not None else 'n/a',
                bool(request.headers.get('HX-Request')),
            )
        return response
