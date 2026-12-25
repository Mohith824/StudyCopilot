"""Asynchronous, non-retrying WhatsApp Cloud API messaging client."""

import re
from typing import Any

import httpx

from app.config import Settings, settings

DEFAULT_TIMEOUT_SECONDS = 10.0
RECIPIENT_PATTERN = re.compile(r"^[1-9][0-9]{7,14}$")
IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")
API_VERSION_PATTERN = re.compile(r"^v[0-9]+(?:\.[0-9]+)?$")


class WhatsAppMessagingError(Exception):
    """Base class for safe-to-display messaging failures."""


class WhatsAppConfigurationError(WhatsAppMessagingError):
    pass


class WhatsAppAuthenticationError(WhatsAppMessagingError):
    pass


class WhatsAppInvalidRecipientError(WhatsAppMessagingError):
    pass


class WhatsAppRateLimitError(WhatsAppMessagingError):
    pass


class WhatsAppRequestTimeoutError(WhatsAppMessagingError):
    pass


class WhatsAppNetworkError(WhatsAppMessagingError):
    pass


class WhatsAppAPIError(WhatsAppMessagingError):
    pass


class WhatsAppUnexpectedResponseError(WhatsAppMessagingError):
    pass


class WhatsAppMessagingService:
    """Send text and approved template messages without automatic retries.

    An injected HTTPX client remains owned by its caller. When omitted, a short-lived
    client is created for each request so this service has no client lifecycle to leak.
    """

    def __init__(
        self,
        config: Settings = settings,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self._config = config
        self._client = client
        self._timeout = httpx.Timeout(timeout_seconds)

    async def send_text(self, recipient: str, text: str) -> str:
        """Send plain text and return the accepted WhatsApp message ID."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text must not be empty")
        if len(text) > 4096:
            raise ValueError("text exceeds the 4096 character limit")
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": self._validate_recipient(recipient),
            "type": "text",
            "text": {"preview_url": False, "body": text},
        }
        return await self._send(payload)

    async def send_template(
        self,
        recipient: str,
        template_name: str,
        language_code: str = "en_US",
        components: list[dict[str, Any]] | None = None,
    ) -> str:
        """Send an approved template, optionally with validated template components."""
        recipient = self._validate_recipient(recipient)
        if not template_name or not IDENTIFIER_PATTERN.fullmatch(template_name):
            raise ValueError("template_name must be a valid template identifier")
        if not language_code or not re.fullmatch(r"[a-z]{2}_[A-Z]{2}", language_code):
            raise ValueError("language_code must use the form en_US")
        template: dict[str, Any] = {"name": template_name, "language": {"code": language_code}}
        if components is not None:
            template["components"] = components
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": recipient,
            "type": "template",
            "template": template,
        }
        return await self._send(payload)

    def _endpoint_and_token(self) -> tuple[str, str]:
        config = self._config
        token = config.whatsapp_access_token
        phone_number_id = config.whatsapp_phone_number_id
        api_version = config.whatsapp_api_version
        if token is None or not token.get_secret_value().strip():
            raise WhatsAppConfigurationError("WhatsApp access token is not configured")
        if not phone_number_id or not IDENTIFIER_PATTERN.fullmatch(phone_number_id):
            raise WhatsAppConfigurationError("WhatsApp phone number ID is missing or invalid")
        if not api_version or not API_VERSION_PATTERN.fullmatch(api_version):
            raise WhatsAppConfigurationError("WhatsApp API version is missing or invalid")
        endpoint = f"https://graph.facebook.com/{api_version}/{phone_number_id}/messages"
        return endpoint, token.get_secret_value()

    @staticmethod
    def _validate_recipient(recipient: str) -> str:
        if not isinstance(recipient, str) or not RECIPIENT_PATTERN.fullmatch(recipient):
            raise WhatsAppInvalidRecipientError("Recipient must be a country-code phone number containing 8 to 15 digits")
        return recipient

    async def _send(self, payload: dict[str, Any]) -> str:
        endpoint, token = self._endpoint_and_token()
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        try:
            if self._client is not None:
                response = await self._client.post(endpoint, headers=headers, json=payload, timeout=self._timeout)
            else:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.post(endpoint, headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            raise WhatsAppRequestTimeoutError("WhatsApp request timed out; delivery acceptance is unknown") from None
        except httpx.RequestError as exc:
            raise WhatsAppNetworkError("WhatsApp network request failed; delivery acceptance is unknown") from None

        if response.status_code < 200 or response.status_code >= 300:
            self._raise_api_error(response)
        try:
            data = response.json()
        except (ValueError, TypeError):
            raise WhatsAppUnexpectedResponseError("WhatsApp returned an invalid success response") from None
        try:
            message_id = data["messages"][0]["id"]
        except (KeyError, IndexError, TypeError):
            raise WhatsAppUnexpectedResponseError("WhatsApp success response did not contain a message ID") from None
        if not isinstance(message_id, str) or not message_id:
            raise WhatsAppUnexpectedResponseError("WhatsApp success response did not contain a valid message ID")
        return message_id

    @staticmethod
    def _raise_api_error(response: httpx.Response) -> None:
        error_code: int | None = None
        try:
            body = response.json()
            code = body.get("error", {}).get("code") if isinstance(body, dict) else None
            error_code = int(code) if code is not None else None
        except (ValueError, TypeError, AttributeError):
            pass

        if response.status_code in (401, 403) or error_code == 190:
            raise WhatsAppAuthenticationError("WhatsApp rejected the access token")
        if response.status_code == 429 or error_code in (4, 17, 32, 613):
            raise WhatsAppRateLimitError("WhatsApp rate limit reached")
        if error_code in (100, 131026, 131030):
            raise WhatsAppInvalidRecipientError("WhatsApp rejected the recipient")
        raise WhatsAppAPIError(f"WhatsApp API request failed with HTTP {response.status_code}")
