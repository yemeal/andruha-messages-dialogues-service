"""Ссылки из текста сообщения в порядке их появления."""

import re
from collections.abc import Iterator
from urllib.parse import urlsplit, urlunsplit

_START = re.compile(
    r"""(?<![\w@/])(?:https?://|www\.)[^\s<>"'«»“”\x00-\x1f\x7f\\\u202a-\u202e\u2066-\u2069]+""",
    re.IGNORECASE,
)
_PAIRS = {")": "(", "]": "[", "}": "{"}
_TRAILING = ".,!?:;…"


def message_links(text: str) -> Iterator[str]:
    if "." not in text and "://" not in text:
        return
    for match in _START.finditer(text):
        raw = match.group().rstrip(_TRAILING)
        for closing, opening in _PAIRS.items():
            unmatched = raw.count(closing) - raw.count(opening)
            while unmatched > 0 and raw.endswith(closing):
                raw = raw[:-1].rstrip(_TRAILING)
                unmatched -= 1
        if raw.lower().startswith("www."):
            raw = "https://" + raw
        try:
            parts = urlsplit(raw)
            host = parts.hostname
            if (
                not host
                or "." not in host
                or parts.username is not None
                or "%" in host
                or any(not part for part in host.split("."))
            ):
                continue
            host = host.encode("idna").decode("ascii").lower()
            if not re.fullmatch(r"[a-z0-9.-]+", host):
                continue
            if parts.port is not None:
                host += f":{parts.port}"
        except ValueError:
            continue
        yield urlunsplit(
            (parts.scheme, host, parts.path or "/", parts.query, parts.fragment)
        )
