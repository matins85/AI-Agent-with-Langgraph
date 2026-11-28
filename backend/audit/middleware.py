"""Lightweight audit middleware — stashes the request on threadlocal
so model save signals can attach the user to audit events.
"""
import threading

_local = threading.local()


def get_current_request():
    return getattr(_local, "request", None)


def get_current_user():
    request = get_current_request()
    if request and hasattr(request, "user"):
        return request.user
    return None


class AuditLogMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        _local.request = request
        try:
            response = self.get_response(request)
        finally:
            if hasattr(_local, "request"):
                del _local.request
        return response
