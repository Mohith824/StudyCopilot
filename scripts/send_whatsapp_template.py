"""Explicitly confirmed manual sender for an approved WhatsApp template."""

import argparse
import asyncio
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.whatsapp_messaging_service import (  # noqa: E402
    WhatsAppMessagingError,
    WhatsAppMessagingService,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Send an approved WhatsApp template to a verified test recipient.")
    parser.add_argument("--recipient", required=True, help="Explicit verified test recipient, country code plus digits")
    parser.add_argument("--template", required=True, help="Approved WhatsApp template name")
    parser.add_argument("--language", default="en_US", help="Template language code (default: en_US)")
    return parser


async def send(args: argparse.Namespace) -> int:
    confirmation = input("This will send a live WhatsApp template message. Type SEND to continue: ")
    if confirmation != "SEND":
        print("Cancelled; no request was sent.")
        return 1
    service = WhatsAppMessagingService()
    try:
        message_id = await service.send_template(args.recipient, args.template, args.language)
    except (WhatsAppMessagingError, ValueError) as exc:
        print(f"Message was not confirmed as sent: {exc}")
        return 1
    print(f"WhatsApp accepted the message. Message ID: {message_id}")
    return 0


def main() -> int:
    return asyncio.run(send(build_parser().parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
