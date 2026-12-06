from __future__ import annotations

import uuid


class CompetitionConflict(ValueError):
    pass


def new_id() -> str:
    return uuid.uuid4().hex


_SECRET_KEYS = {
    "api_key", "password", "token", "access_token", "refresh_token",
    "client_secret", "secret_value",
}


WRITER_LEASE_SECONDS = 600


SERVICE_MEMBER_ID = "competition-control"


def _redact_snapshot(value):
    """Copy JSON-compatible snapshot data without returning credential values."""
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if str(key).lower() in _SECRET_KEYS:
                if item:
                    result[f"{key}_set"] = True
                continue
            result[key] = _redact_snapshot(item)
        return result
    if isinstance(value, list):
        return [_redact_snapshot(item) for item in value]
    return value
