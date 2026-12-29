"""Delivery of password reset tokens.

MetaForge creates reset tokens but sends no email. The host app registers one
sender, at import time or anywhere before the server starts:

    from metaforge.auth import set_password_reset_sender

    def send_reset_email(email: str, name: str, token: str) -> None:
        ...

    set_password_reset_sender(send_reset_email)

The sender runs after the response is sent, so it can't change the answer.
"""

import inspect
import logging
import os
from collections.abc import Awaitable, Callable

from fastapi.concurrency import run_in_threadpool

logger = logging.getLogger(__name__)

EXPOSE_RESET_TOKEN_ENV = "METAFORGE_DEV_EXPOSE_RESET_TOKEN"

# Called as sender(email, name, token)
PasswordResetSender = Callable[[str, str, str], Awaitable[None] | None]

_sender: PasswordResetSender | None = None


def set_password_reset_sender(sender: PasswordResetSender | None) -> None:
    """Set how reset tokens reach users, replacing any earlier sender.

    A plain function runs in a worker thread. An async function runs on the
    server's event loop, so it must not block.

    Args:
        sender: Called with the account's email, its name and the token.
            None removes the current sender.
    """
    global _sender
    _sender = sender


def get_password_reset_sender() -> PasswordResetSender | None:
    """Return the current sender, or None if the host app hasn't set one."""
    return _sender


def reset_token_exposed() -> bool:
    """Whether the development setting that returns reset tokens to the caller is on."""
    return os.environ.get(EXPOSE_RESET_TOKEN_ENV, "").lower() in ("1", "true", "yes")


def warn_if_reset_undeliverable() -> None:
    """Log a warning when reset tokens have no way to reach users."""
    if _sender is None and not reset_token_exposed():
        logger.warning(
            "Password reset tokens are not delivered: no sender is registered. "
            "Call metaforge.auth.set_password_reset_sender() before startup."
        )


async def deliver_reset_token(
    sender: PasswordResetSender, user_id: str, email: str, name: str, token: str
) -> None:
    """Run the sender and log a failure instead of raising it."""
    try:
        if inspect.iscoroutinefunction(sender):
            await sender(email, name, token)
        else:
            result = await run_in_threadpool(sender, email, name, token)
            if inspect.isawaitable(result):  # e.g. an object with an async __call__
                await result
    except Exception as e:
        # Only the type: the message or traceback could contain the token.
        logger.error("Password reset delivery failed for user %s: %s", user_id, type(e).__name__)
