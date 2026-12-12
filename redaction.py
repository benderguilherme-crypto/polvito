"""Redaction minimale des secrets connus avant écriture de preuves."""

from __future__ import annotations

import os
import re
from typing import Any, Mapping


_SECRET_NAME = re.compile(
    r"(?:TOKEN|SECRET|API_KEY|APIKEY|PASSWORD|PASSWD|CREDENTIAL|ACCESS_KEY|PRIVATE_KEY|AUTH_(?:TOKEN|KEY|SECRET)|AUTHORIZATION)",
    re.IGNORECASE,
)


def redact_sensitive(value: Any, environment: Mapping[str, str] | None = None) -> Any:
    """Remplace les valeurs sensibles connues, sans jamais les journaliser."""

    source = os.environ if environment is None else environment
    secrets = sorted(
        {item for name, item in source.items() if _SECRET_NAME.search(name) and len(item) >= 8},
        key=len,
        reverse=True,
    )

    def redact(item: Any) -> Any:
        if isinstance(item, str):
            for secret in secrets:
                item = item.replace(secret, "[REDACTED]")
            return item
        if isinstance(item, Mapping):
            return {key: redact(part) for key, part in item.items()}
        if isinstance(item, list):
            return [redact(part) for part in item]
        if isinstance(item, tuple):
            return tuple(redact(part) for part in item)
        return item

    return redact(value)
