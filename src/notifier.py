"""Telegram Bot API delivery and test notification helpers."""

from __future__ import annotations

import requests

from src.config import REQUEST_TIMEOUT_SECONDS


class TelegramDeliveryError(RuntimeError):
    """Raised when Telegram Bot API returns an error or network failure occurs."""


def send_telegram_message(
    *,
    bot_token: str,
    chat_id: str,
    html_text: str,
    timeout_seconds: int = REQUEST_TIMEOUT_SECONDS,
    session: requests.Session | None = None,
) -> dict[str, object]:
    """Send an HTML-formatted message to the configured Telegram chat."""
    if not bot_token or not chat_id:
        raise TelegramDeliveryError(
            "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be configured"
        )

    endpoint = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    http = session or requests.Session()

    try:
        response = http.post(
            endpoint,
            json={
                "chat_id": chat_id,
                "text": html_text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=timeout_seconds,
        )
    except requests.RequestException as exc:
        # Redact token if requests includes the endpoint URL in exception details.
        safe_msg = str(exc).replace(bot_token, "***")
        raise TelegramDeliveryError(f"Telegram request failed: {safe_msg}") from exc

    if response.status_code != 200:
        safe_body = response.text.replace(bot_token, "***")[:300]
        raise TelegramDeliveryError(
            f"Telegram API returned HTTP {response.status_code}: {safe_body}"
        )

    try:
        data = response.json()
    except ValueError as exc:
        raise TelegramDeliveryError("Telegram API returned invalid JSON") from exc

    if not data.get("ok"):
        desc = str(data.get("description", "Unknown Telegram error")).replace(
            bot_token, "***"
        )
        raise TelegramDeliveryError(f"Telegram API error: {desc}")

    return data


def send_test_ping(
    *,
    bot_token: str,
    chat_id: str,
    timeout_seconds: int = REQUEST_TIMEOUT_SECONDS,
    session: requests.Session | None = None,
) -> dict[str, object]:
    """Send a short test ping to verify Telegram Bot credentials."""
    message = (
        "<b>Tech Digest Bot Connected</b>\n"
        "Your Telegram bot token, chat ID, and HTML formatting are working properly."
    )
    return send_telegram_message(
        bot_token=bot_token,
        chat_id=chat_id,
        html_text=message,
        timeout_seconds=timeout_seconds,
        session=session,
    )
