"""Did the requester type this? The check behind the page tool's verbatim rule (feature 146).

The model that relays a page also reads log lines and device names, which anyone who can reach the
network can write. So the rule that a page carries only the requester's words is checked here, on
text, without the model. Differences in typography are ignored; differences in wording are not.
"""

from __future__ import annotations

import html
import re
import unicodedata
from collections.abc import Sequence

#: Slack sends a link as ``<url>`` or ``<url|label>``; people and models quote either half.
_LINK = re.compile(r"<((?:https?|mailto|tel):[^|<>]+)(?:\|([^<>]*))?>")
_DROPPED = str.maketrans(
    {"‘": "'", "’": "'", "“": '"', "”": '"', "*": None, "`": None}
)
_OPENERS = "\"'([{:,;—–"
_CLOSERS = "\"')]}:,;.!?—–"


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", html.unescape(text)).translate(_DROPPED)
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")  # invisible characters
    return " ".join(text.casefold().split())


def _forms(text: str) -> set[str]:
    """The text with links read as their label, and as their address."""

    return {
        _normalize(_LINK.sub(lambda m: m.group(2) or m.group(1), text)),
        _normalize(_LINK.sub(lambda m: m.group(1), text)),
    }


def _starts_cleanly(text: str, at: int) -> bool:
    """True unless ``at`` is inside a word, number, time or address ("-60", "10:30", "1.5")."""

    if at == 0 or text[at - 1].isspace():
        return True
    return text[at - 1] in _OPENERS and not (at >= 2 and text[at - 2].isdigit())


def _ends_cleanly(text: str, at: int) -> bool:
    if at == len(text) or text[at].isspace():
        return True
    return text[at] in _CLOSERS and not (at + 1 < len(text) and text[at + 1].isalnum())


def _contains(text: str, part: str) -> bool:
    at = text.find(part)
    while at != -1:
        if _starts_cleanly(text, at) and _ends_cleanly(text, at + len(part)):
            return True
        at = text.find(part, at + 1)
    return False


def quoted_from(message: str, typed: Sequence[str]) -> bool:
    """True when ``message`` is a contiguous part of ONE typed message, whole words only."""

    parts = {form.strip(" \"'.!") for form in _forms(message)} - {""}
    return any(
        _contains(source, part) for text in typed for source in _forms(text) for part in parts
    )


def names_typed(recipient: str, typed: Sequence[str]) -> bool:
    """True when every word of ``recipient`` was typed somewhere in the conversation."""

    words = _words(recipient)
    return bool(words) and words <= {word for text in typed for word in _words(text)}


def _words(text: str) -> set[str]:
    return {word for form in _forms(text) for word in re.findall(r"[^\W_]+", form)}
