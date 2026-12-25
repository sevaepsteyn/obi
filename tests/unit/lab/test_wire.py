from __future__ import annotations

from pathlib import Path

from obi.core.lab.wire import Wire, add_tag, read_faults, split_tag

FRAME = bytes(range(12)) + b"\x08\x00" + b"x" * 60
HUB_END = {"router": "hub", "ports": ["ether2", "ether3"], "vlan": 21}
RELAY_END = {"router": "relay", "ports": ["ether5"], "vlan": None}
LINKS = [
    {"name": "a", "ends": [HUB_END, RELAY_END]},
    {
        "name": "b",
        "ends": [HUB_END | {"vlan": 22}, {"router": "metro", "ports": ["ether1"], "vlan": 7}],
    },
]


def _wire(**fault: object) -> Wire:
    return Wire(LINKS, chance=lambda: 0.5, faults={"a": dict(fault)} if fault else {})


def test_tag_round_trip_keeps_priority() -> None:
    vlan, control, bare = split_tag(add_tag(FRAME, 21, b"\xa0\x00"))
    assert (vlan, control[0] >> 5, bare) == (21, 5, FRAME)


def test_retagged_across_the_missing_switch_both_ways() -> None:
    wire = _wire()
    assert wire.forward(("hub", "ether3"), add_tag(FRAME, 21), 1.0) == (
        1.0, ("relay", "ether5"), FRAME,
    )  # fmt: skip
    assert wire.forward(("relay", "ether5"), FRAME, 1.0) == (
        1.0, ("hub", "ether2"), add_tag(FRAME, 21),
    )  # fmt: skip


def test_one_port_two_links_and_no_leak_between_them() -> None:
    wire = _wire()
    result = wire.forward(("hub", "ether2"), add_tag(FRAME, 22), 0.0)
    assert result is not None and result[1:] == (("metro", "ether1"), add_tag(FRAME, 7))
    assert wire.forward(("hub", "ether2"), add_tag(FRAME, 99), 0.0) is None
    assert wire.forward(("hub", "ether2"), FRAME, 0.0) is None
    assert wire.unmatched == 2


def test_cut_stops_both_ways_and_mute_only_one() -> None:
    cut = _wire(cut=["hub"])
    assert cut.forward(("hub", "ether2"), add_tag(FRAME, 21), 0.0) is None
    assert cut.forward(("relay", "ether5"), FRAME, 0.0) is None
    assert cut.forward(("hub", "ether2"), add_tag(FRAME, 22), 0.0) is not None
    mute = _wire(mute=["hub"])
    assert mute.forward(("hub", "ether2"), add_tag(FRAME, 21), 0.0) is None
    assert mute.forward(("relay", "ether5"), FRAME, 0.0) is not None


def test_loss_delay_and_rate() -> None:
    assert _wire(loss=60).forward(("relay", "ether5"), FRAME, 0.0) is None
    assert _wire(loss=40).forward(("relay", "ether5"), FRAME, 0.0) is not None
    late = _wire(delay=20).forward(("relay", "ether5"), FRAME, 1.0)
    assert late is not None and abs(late[0] - 1.02) < 1e-9
    slow = _wire(rate=0.01)  # 10 kbit/s: a 78-byte frame takes about 62 ms
    results = [slow.forward(("relay", "ether5"), FRAME, 0.0) for _ in range(20)]
    sent = [r[0] for r in results if r]
    assert sent == sorted(sent) and 5 < len(sent) < 12


def test_healing_the_last_fault_takes_effect(tmp_path: Path) -> None:
    path = tmp_path / "faults.json"
    old = {"a": {"loss": 20}}
    assert read_faults(path, old) == {}
    path.write_text("{}")
    assert read_faults(path, old) == {}
    path.write_text("{half")
    assert read_faults(path, old) == old
