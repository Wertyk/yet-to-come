"""Match the household's private mailboxes, including inside filenames and URLs."""

import re
from collections.abc import Mapping


def inbox_pattern(address: str) -> re.Pattern[str]:
    # Match escapes in place so naming a mailbox never decodes the surrounding text.
    parts = []
    for char in address:
        escapes = {"".join(f"%{byte:02x}" for byte in variant.encode()) for variant in (char.lower(), char.upper())}
        parts.append(f"(?:{re.escape(char)}|{'|'.join(sorted(escapes))})")
    return re.compile("".join(parts), re.IGNORECASE)


class PrivateInboxes:
    def __init__(self, names: Mapping[str, str]) -> None:
        self._patterns = [(inbox_pattern(a), names[a]) for a in sorted(names, key=len, reverse=True) if a]

    def contains(self, text: str) -> bool:
        return any(pattern.search(text) for pattern, _ in self._patterns)

    def substitute(self, text: str) -> str:
        for pattern, name in self._patterns:
            text = pattern.sub(name, text)
        return text
