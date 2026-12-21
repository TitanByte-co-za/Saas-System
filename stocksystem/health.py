"""Minimal, data-free process and database health endpoints for hosting probes."""
from django.db import DatabaseError, connection
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET


def _database_check():
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
        return cursor.fetchone() == (1,)


@require_GET
@never_cache
def liveness(request):
    response = JsonResponse({"status": "ok"})
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Frame-Options"] = "DENY"
    response["Referrer-Policy"] = "no-referrer"
    return response


@require_GET
@never_cache
def readiness(request):
    try:
        available = _database_check()
    except DatabaseError:
        available = False
    response = JsonResponse(
        {"status": "ok" if available else "unavailable"},
        status=200 if available else 503,
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Frame-Options"] = "DENY"
    response["Referrer-Policy"] = "no-referrer"
    return response
