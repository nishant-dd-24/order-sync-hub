"""What an answer from Shopify or the ERP means for the event being handled."""

from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx


class Retry(Exception):
    """Try again later, until the attempts are used up.

    hold: for so many seconds the other side may still be busy with the request. Until then, no event of
    the same order may be handled.
    """

    def __init__(self, reason: str, message: str, wait: float = 0, hold: float = 0):
        super().__init__(message)
        self.reason = reason
        self.wait = wait
        self.hold = hold


class Park(Exception):
    """Trying again cannot help. A person has to look at it."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


class Settle(Exception):
    """Shopify's figure has moved. Wait for the webhook that may explain it."""


def call(http: httpx.Client, side: str, method: str, url: str, **request) -> httpx.Response:
    """Send a request. No answer at all means the side is unavailable."""
    try:
        return http.request(method, url, **request)
    except httpx.TransportError as error:
        raise Retry(f"{side}_unavailable", f"{side}: {type(error).__name__}") from error


def check(answer: httpx.Response, side: str) -> None:
    """Raise what a status other than 2xx means."""
    status, message = answer.status_code, f"{side} answered {answer.status_code}"
    if answer.is_success:
        return
    if status in (408, 425) or status >= 500:
        raise Retry(f"{side}_unavailable", message)
    if status == 429:
        raise Retry("rate_limited", message, wait=_retry_after(answer))
    if status in (401, 403):
        raise Park("auth", message)
    if status == 422:
        raise Park(_code_in(answer) or "validation", message)
    raise Park("validation", message)


def from_code(code: str | None, message: str) -> Exception:
    """The meaning of a code in GraphQL `errors` or `userErrors`. They arrive with a 200."""
    match code:
        case "INTERNAL_SERVER_ERROR" | "IDEMPOTENCY_CONCURRENT_REQUEST" | "IDEMPOTENCY_PREVIOUS_ATTEMPT_FAILED":
            return Retry("shopify_unavailable", f"{code}: {message}")
        case "CHANGE_FROM_QUANTITY_STALE":
            return Settle(message)
        case "ACCESS_DENIED":
            return Park("auth", f"{code}: {message}")
        case "ITEM_NOT_STOCKED_AT_LOCATION":
            return Park("not_stocked", message)
    return Park("validation", f"{code}: {message}")


def _retry_after(answer: httpx.Response) -> float:
    """Seconds from the Retry-After header, which holds a number or a date."""
    text = answer.headers.get("Retry-After", "")
    try:
        return float(text)
    except ValueError:
        pass
    try:
        return max((parsedate_to_datetime(text) - datetime.now(UTC)).total_seconds(), 0)
    except (TypeError, ValueError):
        return 0


def _code_in(answer: httpx.Response) -> str | None:
    try:
        return str(answer.json()["code"])[:100]
    except (ValueError, KeyError, TypeError):
        return None
