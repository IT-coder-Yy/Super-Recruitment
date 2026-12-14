"""发送到在线模型前使用的本地脱敏工具。"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from string import ascii_letters, digits
from typing import Any


# 只折叠联系方式可能用到的全角字符，保留中文标点等原文证据。
_CONTACT_CHARS = {ord(c) + 0xFEE0: c for c in ascii_letters + digits + "@._%+-"}
EMAIL_PATTERN = re.compile(
    r"(?<![\w.%+-])([\w.%+-])[\w.%+-]*[ \t]*@[ \t]*((?:[A-Z0-9-]+\.)+[A-Z]{2,})(?![\w-])",
    re.IGNORECASE | re.ASCII,
)
PHONE_PATTERN = re.compile(
    r"(?<!\d)(?:(?:\+?86|0086)[-\s]*)?(1[3-9]\d)[-\s\u2010-\u2014]*(\d{4})[-\s\u2010-\u2014]*(\d{4})(?!\d)"
)
ID_CARD_PATTERN = re.compile(
    r"(?<![0-9A-Z])(\d{6})(\d{8})(\d{3}[0-9X])(?![0-9A-Z])",
    re.IGNORECASE,
)
LEGACY_ID_CARD_PATTERN = re.compile(r"(?<!\d)(\d{6})(\d{5})(\d{4})(?!\d)")


def iter_contacts(text: str) -> Iterator[tuple[str, str]]:
    source = text.translate(_CONTACT_CHARS)
    if "@" in source:
        for match in EMAIL_PATTERN.finditer(source):
            yield "email", "".join(match.group().split())
        # QQ 邮箱等可能用纯数字账号，不能当作额外的手机号。
        source = EMAIL_PATTERN.sub("@", source)
    for match in PHONE_PATTERN.finditer(source):
        yield "phone", "".join(match.groups())


def extract_contact_info(text: str | None) -> dict[str, str | None]:
    """在本地提取联系方式，供入库使用；提取结果不会发送给在线模型。"""
    contacts = {}
    for key, value in iter_contacts(text or ""):
        contacts.setdefault(key, value)
    id_match = ID_CARD_PATTERN.search(text or "") or LEGACY_ID_CARD_PATTERN.search(text or "")
    return {"phone": contacts.get("phone"), "email": contacts.get("email"), "id_card": id_match.group() if id_match else None}


def redact_text(text: str | None) -> str:
    """脱敏文本中的邮箱、身份证号和中国大陆手机号。"""

    if not text:
        return ""

    source = text.translate(_CONTACT_CHARS)
    redacted = EMAIL_PATTERN.sub(
        lambda match: f"{match.group(1)}***@{match.group(2)}",
        source,
    )
    redacted = ID_CARD_PATTERN.sub(
        lambda match: f"{match.group(1)}********{match.group(3)[-4:]}",
        redacted,
    )
    redacted = LEGACY_ID_CARD_PATTERN.sub(
        lambda match: f"{match.group(1)}*****{match.group(3)}",
        redacted,
    )
    redacted = PHONE_PATTERN.sub(
        lambda match: f"{match.group(1)}****{match.group(3)}",
        redacted,
    )
    return redacted if redacted != source else text


def redact_data(value: Any) -> Any:
    """递归脱敏可 JSON 序列化的数据，同时保持原容器结构。"""

    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {key: redact_data(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [redact_data(item) for item in value]
    return value
