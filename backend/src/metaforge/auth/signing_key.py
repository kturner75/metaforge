"""The key that signs sign-in, password reset and warning tokens.

The API and the MCP server both get it here. Without a usable METAFORGE_SECRET_KEY,
each process signs with a random key of its own.
"""

import logging
import os
import secrets

logger = logging.getLogger(__name__)

SECRET_KEY_ENV = "METAFORGE_SECRET_KEY"

# Defaults of earlier versions. They are public, so they count as not set.
_PUBLIC_KEYS = frozenset(
    {
        "dev-secret-key-change-in-production",
        "default-secret-key-change-in-production",
    }
)

# Made once per process, so metadata reloads and later starts keep it. Never log it.
_process_key = secrets.token_urlsafe(32)


def _configured_key() -> str | None:
    """The setting exactly as given, or None if it can't be used."""
    value = os.environ.get(SECRET_KEY_ENV, "")
    return value if value.strip() and value not in _PUBLIC_KEYS else None


def get_signing_key() -> str:
    """Return the key from the setting, or this process's random key."""
    return _configured_key() or _process_key


def warn_if_signing_key_random() -> None:
    """Log a warning when tokens are signed with this process's random key."""
    if _configured_key() is None:
        logger.warning(
            "%s is missing, blank or a public default, so this process signs tokens with a "
            "random key. People have to sign in again after a restart, and several server "
            "processes don't accept each other's tokens. Set %s to the same long random "
            "value on every process.",
            SECRET_KEY_ENV,
            SECRET_KEY_ENV,
        )
