"""Domain models for outbound transactional notifications."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class EmailAttachment:
    filename: str
    content: bytes
    content_type: str = "application/pdf"


@dataclass(frozen=True)
class OutboundEmail:
    to: str
    subject: str
    html: str
    text: str | None = None
    from_email: str | None = None
    from_name: str | None = None
    reply_to: str | None = None
    tags: list[dict[str, str]] = field(default_factory=list)
    attachments: list[EmailAttachment] = field(default_factory=list)
    # Extra MIME headers, e.g. List-Unsubscribe on marketing email.
    headers: dict[str, str] = field(default_factory=dict)

    def from_header(self, default_email: str, default_name: str) -> str:
        email = (self.from_email or default_email).strip()
        name = (self.from_name or default_name).strip()
        return f"{name} <{email}>" if name else email
