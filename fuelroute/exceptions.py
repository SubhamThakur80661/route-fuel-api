"""DRF exception handler: unify every API error as {"error": msg}."""
from rest_framework.views import exception_handler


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


def custom_exception_handler(exc, context):
    response = exception_handler(exc, context)
    if response is None:
        return None
    response.data = {"error": _flatten(response.data)}
    return response
