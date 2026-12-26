"""Shared phone normalization used by student records and WhatsApp identity checks."""


def normalize_phone(phone: str) -> str:
    """Return the project's normalized international format (leading plus + digits)."""
    return "+" + "".join(ch for ch in phone if ch.isdigit())
