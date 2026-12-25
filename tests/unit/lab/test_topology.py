from __future__ import annotations

from obi.core.lab.convert import convert, hardware_ports, prepare_commands
from obi.core.lab.topology import Attachment, RouterConfig, build, config_lines

from .configs import HUB, METRO, RELAY

ALL = {n: RouterConfig.parse(n, t) for n, t in [("hub", HUB), ("relay", RELAY), ("metro", METRO)]}


def _links(*names: str):
    topology = build([ALL[n] for n in names], ALL)
    return {link.name: link for link in topology.links}, topology.skipped


def test_direct_link_ends_at_the_enabled_access_port() -> None:
    links, _ = _links("hub", "relay")
    link = links["hub--relay"]
    assert link.a.attachment == Attachment(("ether1",))
    assert link.b.attachment == Attachment(("sfp-sfpplus1",))


def test_old_style_addresses_through_bridge_bond_and_vlan_range() -> None:
    links, _ = _links("hub", "relay")
    link = links["hub--relay#2"]
    assert link.a.attachment == Attachment(("ether2", "ether3"), 21)
    assert link.b.attachment == Attachment(("ether5",))


def test_two_links_share_a_port_by_vlan() -> None:
    links, _ = _links("hub", "metro")
    assert [link.a.attachment for link in links.values()] == [
        Attachment(("ether4",), 31),
        Attachment(("ether4",), 32),
    ]


def test_every_link_left_out_has_a_reason() -> None:
    _, skipped = _links("hub", "relay")
    assert {(s.address, s.reason) for s in skipped} == {
        ("169.254.9.4", "metro is not in the lab"),
        ("169.254.9.6", "metro is not in the lab"),
        ("169.254.9.8", "wg-far is a tunnel"),
    }


def test_disabled_address_does_not_own_a_link() -> None:
    links, _ = _links("hub", "relay", "metro")
    assert {link.b.router for link in links.values() if link.a.address == "169.254.9.0"} == {
        "relay"
    }


def test_wrapped_lines_are_joined() -> None:
    assert config_lines(HUB)[-1].endswith(r'{\n accept; }"')


def test_conversion_accounts_for_every_line() -> None:
    result = convert(ALL["hub"])
    assert len(result.commands) + len(result.left_out) == len(config_lines(HUB))
    assert [reason for _, reason in result.left_out] == ["switch chip"]


def test_hardware_only_settings_go_and_the_rest_of_the_line_stays() -> None:
    commands = convert(ALL["hub"]).commands
    assert "/interface ethernet set [ find name=ether1 ] name=ether1-hub-ptp-relay-60" in commands
    bond = next(c for c in commands if "bonding" in c)
    assert "mode=active-backup" in bond and "primary=ether2-sw-a" in bond
    assert "hash" not in bond


def test_bond_ports_get_room_for_a_vlan_tag() -> None:
    result = convert(ALL["hub"])
    assert result.bonded == ["ether2", "ether3"]
    commands = prepare_commands(result.ports, "x", result.bonded)
    assert "/interface ethernet set [ find name=ether3 ] mtu=1520" in commands


def test_ports_are_renamed_without_a_clash() -> None:
    names = {f"ether{n}" for n in range(1, 40)}
    ports = hardware_ports(ALL["relay"])
    assert ports[:2] == ["ether1", "ether2"] and ports[-1] == "sfp-sfpplus2"
    for command in prepare_commands(ports, "x"):
        if "default-name=" not in command:
            continue
        old = command.split("default-name=")[1].split()[0]
        new = command.split(" name=")[1]
        names.remove(old)
        assert new not in names
        names.add(new)
