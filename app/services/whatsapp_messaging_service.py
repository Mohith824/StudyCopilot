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

    def __init__(
        self,
        message: str,
        *,
        http_status: int | None = None,
        meta_error_code: int | None = None,
        meta_error_subcode: int | None = None,
        meta_error_message: str | None = None,
        meta_error_details: str | None = None,
        meta_trace_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.meta_error_code = meta_error_code
        self.meta_error_subcode = meta_error_subcode
        self.meta_error_message = meta_error_message
        self.meta_error_details = meta_error_details
        self.meta_trace_id = meta_trace_id


class WhatsAppConfigurationError(WhatsAppMessagingError):
    pass


class WhatsAppAuthenticationError(WhatsAppMessagingError):
    pass


class WhatsAppPermissionError(WhatsAppMessagingError):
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

    An injected HTTPX client remains owned and configured by its caller. When omitted,
    a short-lived client uses the explicit trust_env setting and verified TLS for each
    request, so this service has no client lifecycle to leak.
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
        self.last_error: WhatsAppMessagingError | None = None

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
        self.last_error = None
        endpoint, token = self._endpoint_and_token()
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        try:
            if self._client is not None:
                response = await self._client.post(endpoint, headers=headers, json=payload, timeout=self._timeout)
            else:
                async with httpx.AsyncClient(
                    timeout=self._timeout,
                    trust_env=self._config.whatsapp_httpx_trust_env,
                    verify=True,
                ) as client:
                    response = await client.post(endpoint, headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            raise WhatsAppRequestTimeoutError("WhatsApp request timed out; delivery acceptance is unknown") from None
        except httpx.RequestError as exc:
            raise WhatsAppNetworkError("WhatsApp network request failed; delivery acceptance is unknown") from None

        if response.status_code < 200 or response.status_code >= 300:
            try:
                self._raise_api_error(response, self._config, _request_string_values(payload))
            except WhatsAppMessagingError as exc:
                self.last_error = exc
                raise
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
    def _raise_api_error(
        response: httpx.Response,
        config: Settings | None = None,
        request_strings: tuple[str, ...] = (),
    ) -> None:
        error_code: int | None = None
        error_subcode: int | None = None
        error_message = None
        error_details = None
        trace_id = None
        try:
            body = response.json()
            error = body.get("error") if isinstance(body, dict) else None
            if isinstance(error, dict):
                error_code = _safe_meta_integer(error.get("code"))
                error_subcode = _safe_meta_integer(error.get("error_subcode"))
                error_message = _sanitize_meta_text(error.get("message"), config, request_strings)
                error_data = error.get("error_data")
                if isinstance(error_data, dict):
                    error_details = _sanitize_meta_text(error_data.get("details"), config, request_strings)
            if isinstance(body, dict):
                raw_trace = body.get("fbtrace_id")
                if isinstance(raw_trace, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", raw_trace):
                    trace_id = _sanitize_meta_text(raw_trace, config, request_strings)
        except (ValueError, TypeError, AttributeError):
            pass

        diagnostics = {
            "http_status": response.status_code,
            "meta_error_code": error_code,
            "meta_error_subcode": error_subcode,
            "meta_error_message": error_message,
            "meta_error_details": error_details,
            "meta_trace_id": trace_id,
        }
        if response.status_code == 401 or error_code == 190:
            raise WhatsAppAuthenticationError("WhatsApp rejected authentication", **diagnostics)
        if response.status_code == 403 or error_code in (10, 200):
            raise WhatsAppPermissionError("WhatsApp rejected the requested permission", **diagnostics)
        if response.status_code == 429 or error_code in (4, 17, 32, 613):
            raise WhatsAppRateLimitError("WhatsApp rate limit reached", **diagnostics)
        if error_code in (100, 131026, 131030):
            raise WhatsAppInvalidRecipientError("WhatsApp rejected the recipient", **diagnostics)
        raise WhatsAppAPIError("WhatsApp API request was rejected", **diagnostics)


def _safe_meta_integer(value: Any) -> int | None:
    """Accept only bounded numeric provider codes; never retain provider text."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and -(2**31) <= value <= 2**31 - 1:
        return value
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,10}", value):
        parsed = int(value)
        return parsed if -(2**31) <= parsed <= 2**31 - 1 else None
    return None


def _request_string_values(value: Any) -> tuple[str, ...]:
    found: list[str] = []
    if isinstance(value, str) and len(value) >= 4:
        found.append(value)
    elif isinstance(value, dict):
        for key, child in value.items():
            found.extend(_request_string_values(key))
            found.extend(_request_string_values(child))
    elif isinstance(value, (list, tuple)):
        for child in value:
            found.extend(_request_string_values(child))
    return tuple(found)


def _sanitize_meta_text(value: Any, config: Settings | None, request_strings: tuple[str, ...]) -> str | None:
    """Keep a short provider explanation while removing known secrets and identifiers."""
    if not isinstance(value, str):
        return None
    text = " ".join("".join(char if char.isprintable() else " " for char in value).split())
    text = re.sub(r"(?<!\w)\+?[0-9][0-9\s().-]{6,}[0-9](?!\w)", "[phone redacted]", text)
    text = re.sub(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", "[email redacted]", text, flags=re.IGNORECASE)
    text = re.sub(r"\b[0-9a-fA-F]{24}\b", "[identifier redacted]", text)
    if config is not None:
        for secret in (config.whatsapp_access_token, config.whatsapp_app_secret, config.whatsapp_verify_token):
            if secret is not None:
                raw = secret.get_secret_value()
                if raw:
                    text = text.replace(raw, "[redacted]")
    for submitted in sorted(set(request_strings), key=len, reverse=True):
        if submitted and submitted in text:
            text = text.replace(submitted, "[redacted]")
    text = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/-]+=*", "Bearer [redacted]", text)
    text = re.sub(r"(['\"]).*?\1", "[quoted value redacted]", text)
    return text[:500] or None
