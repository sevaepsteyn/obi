"""Unit (feature 146): is this page text, or this recipient, something the requester typed?"""

from __future__ import annotations

import pytest

from obi.paging.verbatim import names_typed, quoted_from


@pytest.mark.parametrize(
    ("message", "typed"),
    [
        ("generator down at NOC", "page mira: generator down at NOC"),
        ("generator down at NOC", "page mira:generator down at NOC."),
        ("Generator down at NOC.", "tell mira generator down at noc"),
        ("don't climb", "page mira “don’t climb”"),
        ('"hi there"', "page mira hi   there\nthanks"),
        ("R&D link < 5 Mbps", "page mira: R&amp;D link &lt; 5 Mbps"),
        ("see example.net", "page mira: see <http://example.net|example.net>"),
        ("see http://example.net", "page mira: see <http://example.net|example.net>"),
        ("core is down", "page mira: *core* is `down`"),
        ("RSSI is -60", "page mira: RSSI is -60"),
        ("back at 10:30", "page mira, back at 10:30, thanks"),
    ],
)  # fmt: skip
def test_the_requesters_words_match(message: str, typed: str) -> None:
    assert quoted_from(message, [typed])


@pytest.mark.parametrize(
    ("message", "typed"),
    [
        ("core is up", ["page mira: core is down"]),
        ("core is down, reboot it", ["page mira: core is down"]),
        ("ore is down", ["page mira: core is down"]),
        ("core is dow", ["page mira: core is down"]),
        ("60 dBm", ["page mira: -60 dBm"]),
        ("30 restart", ["page mira: at 10:30 restart"]),
        ("5 Mbps", ["page mira: 1.5 Mbps"]),
        ("restart at 10", ["page mira: restart at 10:30"]),
        ("core is down", ["page mira: core", "is down"]),  # never assembled from fragments
        ("anything", []),
        ("", ["page mira"]),
        ('"."', ["page mira"]),
    ],
)
def test_anything_else_does_not(message: str, typed: list[str]) -> None:
    assert not quoted_from(message, typed)


def test_recipient_words_may_span_messages() -> None:
    typed = ["page Alex: hi", "the one named Won"]
    assert names_typed("alex won", typed)
    assert names_typed("wan on call", ["page WAN on-call: hi"])
    assert names_typed("430", ["page 430 hi"])


def test_a_recipient_nobody_typed_does_not_match() -> None:
    assert not names_typed("mira", ["why is the core down?"])
    assert not names_typed("al", ["page alex"])  # whole words only
    assert not names_typed("--", ["page alex --"])
