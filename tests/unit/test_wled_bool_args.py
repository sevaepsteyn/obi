"""Feature 142 (US6): on/off arguments are read by meaning — bool("false") is True."""

from __future__ import annotations

import pytest

from obi.core.toolset import _bool_arg


@pytest.mark.parametrize(
    ("value", "expected"),
    [(True, True), (False, False), ("false", False), ("Off", False), ("0", False), (0, False),
     ("true", True), (" ON ", True), (1, True), (None, None)],
)  # fmt: skip
def test_meaning(value: object, expected: bool | None) -> None:
    assert _bool_arg({"power": value}, "power") is expected


@pytest.mark.parametrize("value", ["maybe", "", 2, []])
def test_unclear_values_are_refused(value: object) -> None:
    with pytest.raises(ValueError, match="power"):
        _bool_arg({"power": value}, "power")
