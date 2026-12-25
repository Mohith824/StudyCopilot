"""Validated WhatsApp Cloud API webhook payload models."""

from pydantic import BaseModel, ConfigDict, Field


class WhatsAppModel(BaseModel):
    model_config = ConfigDict(extra="allow")


class WhatsAppText(WhatsAppModel):
    body: str


class WhatsAppMessage(WhatsAppModel):
    id: str
    type: str
    from_: str | None = Field(default=None, alias="from")
    timestamp: str | None = None
    user_id: str | None = None
    text: WhatsAppText | None = None


class WhatsAppStatus(WhatsAppModel):
    id: str
    status: str
    recipient_id: str | None = None
    timestamp: str | None = None


class WhatsAppMetadata(WhatsAppModel):
    phone_number_id: str | None = None
    display_phone_number: str | None = None


class WhatsAppContact(WhatsAppModel):
    wa_id: str | None = None
    user_id: str | None = None


class WhatsAppValue(WhatsAppModel):
    metadata: WhatsAppMetadata | None = None
    contacts: list[WhatsAppContact] = Field(default_factory=list)
    messages: list[WhatsAppMessage] = Field(default_factory=list)
    statuses: list[WhatsAppStatus] = Field(default_factory=list)


class WhatsAppChange(WhatsAppModel):
    value: WhatsAppValue
    field: str | None = None


class WhatsAppEntry(WhatsAppModel):
    id: str | None = None
    changes: list[WhatsAppChange] = Field(default_factory=list)


class WhatsAppWebhookPayload(WhatsAppModel):
    object: str
    entry: list[WhatsAppEntry] = Field(default_factory=list)


class IncomingWhatsAppMessage(BaseModel):
    message_id: str
    sender_phone_number: str | None = None
    business_scoped_user_id: str | None = None
    message_type: str
    text_content: str | None = None
    timestamp: str | None = None
    receiving_phone_number_id: str | None = None


class WhatsAppDeliveryStatus(BaseModel):
    message_id: str
    status: str
    recipient_phone_number: str | None = None
    timestamp: str | None = None
    receiving_phone_number_id: str | None = None
