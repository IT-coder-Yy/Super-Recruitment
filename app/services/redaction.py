"""发送到在线模型前使用的本地脱敏工具。"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from string import ascii_letters, digits
from typing import Any


# 只折叠联系方式可能用到的全角字符，保留中文标点等原文证据。
_CONTACT_CHARS = {ord(c) + 0xFEE0: c for c in ascii_letters + digits + "@._%+-"}
# 先按分隔符取完整地址，用于脱敏。仅将能完整识别的邮箱用作收件人。
_SEPARATORS = r"""\s,，。;；:：、()（）<>【】\[\]|｜"“”"""
EMAIL_PATTERN = re.compile(
    rf"(?<![^{_SEPARATORS}])(?:电子邮箱|邮箱|电子邮件)?([^{_SEPARATORS}@]+)[ \t]*@[ \t]*([\w-]+(?:\.[\w-]+)+)"
)
_EMAIL_END = re.compile(rf"\.?(?:$|[{_SEPARATORS}])")
# 竖线也可能是账号的一部分，不能只取右侧。未组成完整地址的 @ 也占据原有顺序。
_EMAIL_OR_AT = re.compile(rf"(?<![|｜]){EMAIL_PATTERN.pattern}|@")
_OTHER_CONTACT = re.compile(r"非本人|联系人|维护人|负责人|推荐人|证明人|管理员|maintainer|emergency contact", re.I)
# 地址后的括号或同一行末尾的角色列不能包含另一个地址。
_CONTACT_NOTE = re.compile(
    r">?(?:\s*[（(【\[][^@）)】\]\r\n]*[）)】\]]|[ \t\u3000|｜]+\w+(?: +\w+)*[ \t\u3000|｜]*\r?$)", re.M,
)
# 自动提取、手工保存和浏览器共用地址校验。脱敏仍使用上面的宽匹配。
_MAIL_CHARS = r"a-zA-Z0-9_!#$%&'*+\-\/=?^`\{\}~"
_MAIL_ATOM = rf"[{_MAIL_CHARS}\|]+"
# 竖线也可在合法账号内。整段扫描而不在每个竖线后重试，保留表格中独立的分栏符。
_MASK_EMAIL = re.compile(
    rf"{EMAIL_PATTERN.pattern}|"
    rf"([{_MAIL_CHARS}.|｜](?:[{_MAIL_CHARS}.]|[|｜][^\S\r\n]*+)*+)(?:[ \t]*+@[ \t]*+([a-zA-Z0-9.-]+))?"
)
_DOMAIN_LABEL = r"[a-zA-Z0-9](?:[a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?"
CANDIDATE_EMAIL = re.compile(rf"(?=.{{1,254}}$){_MAIL_ATOM}(?:\.{_MAIL_ATOM})*@{_DOMAIN_LABEL}(?:\.{_DOMAIN_LABEL})+", re.ASCII)
# 原文可能混入 Markdown 标记等，自动填入收件人时只识别常见写法。
_RECIPIENT = re.compile(r"[\w.%+-]+@.+\.[a-z]{2,}", re.I | re.ASCII)
PHONE_PATTERN = re.compile(
    r"(?<!\d)(?:(?:\+?86|0086)[-\s]*)?(1[3-9]\d)[-\s\u2010-\u2014]*(\d{4})[-\s\u2010-\u2014]*(\d{4})(?!\d)"
)
ID_CARD_PATTERN = re.compile(
    r"(?<![0-9A-Z])(\d{6})(\d{8})(\d{3}[0-9X])(?![0-9A-Z])",
    re.IGNORECASE,
)
LEGACY_ID_CARD_PATTERN = re.compile(r"(?<!\d)(\d{6})(\d{5})(\d{4})(?!\d)")


def _uncertain_recipient(prefix: str, note: re.Match | None) -> bool:
    # 只在行首的本人资料栏目重新判断，保留“联系人（非本人）”等跨行归属说明。
    prefix = re.split(
        r"^[^\w\r\n]*(?:本人|候选人|个人信息|基本信息|candidate)(?=\b|(?:电子)?邮|联系|姓名|信息|资料|手机|电话)",
        prefix, flags=re.I | re.M,
    )[-1]
    if _OTHER_CONTACT.search(prefix) or (note and _OTHER_CONTACT.search(note[0])):
        return True
    if re.search(r"(?:邮箱|邮件|e-?mail)\s*[:：|｜\t]\s*(?:暂?无|未填写|未提供|待补充|none|n/?a)(?:\s|$)", prefix, re.I):
        return True
    # 分隔符需与前一列分开。即使账号恰好是 email 或手机号也不能只取右侧。
    left = prefix.rstrip().rstrip('<（(【[“"').rstrip()
    if not left.endswith(("|", "｜")):
        return False
    previous = left[:-1]
    if re.search(r"[a-z0-9]$|(?:邮箱|邮件|e-?mail)\s*[:：]\s*[^|｜\s]+\s*$", previous, re.I):
        return True
    column = re.split(r"[|｜\r\n]", previous)[-1].strip()
    return not (
        re.fullmatch(r"(?:电子)?邮[箱件]|e-?mail|(?:姓\s*名|name)\s*[:：]\s*[\w·.'-]+(?: [a-z.'-]+)?", column, re.I)
        or PHONE_PATTERN.fullmatch(re.sub(r"^(?:手机(?:号)?|电话|phone|tel)\s*[:：]\s*", "", column, flags=re.I))
    )


def iter_contacts(text: str) -> Iterator[tuple[str, str | None]]:
    source = text.translate(_CONTACT_CHARS)
    if "@" in source:
        # 文档换行可能拆开否定词，先统一前后两种位置的归属说明。
        source = re.sub(r"(?:非|不是)\s*(?:本人|候选人)", "非本人", source)
        start = 0
        for match in _EMAIL_OR_AT.finditer(source):
            # 首个地址不可靠时留待人工补齐，不能顺延到项目联系人等其他人的邮箱。
            prefix = source[start:match.start()]
            start = match.end()
            if not match[1] or _uncertain_recipient(prefix, _CONTACT_NOTE.match(source, start)):
                yield "email", None
                continue
            address = "@".join(match.groups())
            valid = CANDIDATE_EMAIL.fullmatch(address) and _EMAIL_END.match(source, match.end()) and _RECIPIENT.fullmatch(address)
            yield "email", address if valid else None
        # QQ 邮箱等可能用纯数字账号，不能当作额外的手机号。
        source = _MASK_EMAIL.sub(lambda m: "@" if "@" in m[0] else m[0], source)
    for line in source.splitlines():
        for match in PHONE_PATTERN.finditer(line):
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

    # 全角转换一对一，只用转换后的副本定位。其余内容必须能逐字回溯到原文。
    source = text.translate(_CONTACT_CHARS)
    # 星号账号可能与同一段的其他邮箱掩码重合。这种情况下连域名一起遮住。
    keep_domain = "*@" not in source
    spans = []
    for m in _MASK_EMAIL.finditer(source):
        if not (domain := m[2] or m[4]):
            continue
        i = 1 if m[1] else 3
        masked = f"{m[i][0]}***@{domain}" if keep_domain and not source.startswith("@", m.end()) else "***"
        spans.append((m.start(i), m.end(), m.end(i), masked))
    for pattern, mask in ((ID_CARD_PATTERN, "********"), (LEGACY_ID_CARD_PATTERN, "*****"), (PHONE_PATTERN, "****")):
        spans.extend((m.start(), m.end(), m.end(), m[1] + mask + m[3]) for m in pattern.finditer(source))
    parts, cursor, masked_until = [], 0, 0
    for start, end, mask_end, replacement in sorted(spans, key=lambda span: span[0]):
        if start >= cursor:
            parts.extend((text[cursor:start], replacement))
            cursor, masked_until = end, mask_end
        elif end > masked_until:
            # 数字邮箱的账号已被遮盖。其他重叠匹配可能露出另一项，合并后整体遮盖。
            parts[-1] = "***"
            cursor = masked_until = max(cursor, end)
    return "".join(parts) + text[cursor:]


def redact_data(value: Any) -> Any:
    """递归脱敏可 JSON 序列化的数据，同时保持原容器结构。"""

    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {key: redact_data(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [redact_data(item) for item in value]
    return value
