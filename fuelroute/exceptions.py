"""DRF exception handler: structured error envelope.

Every API error is ``{"error": {"code", "message", ...}}`` with a
machine-readable ``code``, a human ``message``, and — where useful —
``fields`` (per-field validation messages) or ``detail`` (structured
context such as the uncovered segment of an infeasible plan).
"""
from rest_framework.views import exception_handler

_STATUS_CODES = {
    400: "validation_error",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    429: "rate_limited",
    500: "server_error",
}


def _flatten(data):
    if isinstance(data, dict):
        parts = []
        for field, msgs in data.items():
            if isinstance(msgs, (list, tuple)):
                parts.extend(f"{field}: {m}" for m in msgs)
            else:
                parts.append(f"{field}: {_flatten(msgs)}")
        return "; ".join(parts)
    if isinstance(data, (list, tuple)):
        return "; ".join(_flatten(m) for m in data)
    return str(data)


def _fields(data):
    """Per-field messages as plain strings, when data is a field dict."""
    if not isinstance(data, dict):
        return None
    fields = {}
    for field, msgs in data.items():
        if isinstance(msgs, (list, tuple)):
            fields[field] = [str(m) for m in msgs]
        else:
            fields[field] = [str(msgs)]
    return fields or None


def error_envelope(code, message, detail=None, fields=None):
    error = {"code": code, "message": message}
    if fields:
        error["fields"] = fields
    if detail:
        error["detail"] = detail
    return {"error": error}


def custom_exception_handler(exc, context):
    response = exception_handler(exc, context)
    if response is None:
        return None
    code = _STATUS_CODES.get(response.status_code, "error")
    fields = _fields(response.data) if response.status_code == 400 else None
    response.data = error_envelope(
        code, _flatten(response.data), fields=fields)
    return response
