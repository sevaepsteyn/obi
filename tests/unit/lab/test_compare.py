from __future__ import annotations

from dataclasses import replace

from obi.core.lab.compare import Snapshot, compare, entries

UP = {"ospf": "Full", "bfd": "up"}
DOWN = {"ospf": "none", "bfd": "none"}
OLD = """# header
/interface bridge add name=bridge
/ip route add blackhole dst-address=203.0.113.0/24 gateway="" suppress-hw-offload=no
/ip route add blackhole dst-address=198.51.100.0/24 gateway="" suppress-hw-offload=no
/ip dhcp-client add interface=wan use-peer-dns=no
/ip ssh set always-allow-password-login=yes forwarding-enabled=both
/routing filter rule add chain=in rule="accept;"
"""
NEW = """# header
/interface bridge add name=bridge
/ip route add blackhole dst-address=203.0.113.0/24 gateway=""
/ip route add blackhole dst-address=198.51.100.0/24 gateway=""
/ip dhcp-client

add interface=wan name=wan use-peer-dns=no
/ip dhcp-client add interface=lab-mgmt name=ether1
/ip ssh set forwarding-enabled=both password-authentication=yes
/routing filter rule add chain=in rule="accept;"
"""
BEFORE = Snapshot(
    "7.1", OLD, 0, {"hub--far": {"hub": UP, "far": UP}}, {"far": {("10.0.0.0/24", "a")}}
)


def test_rewritten_lines_are_grouped_and_nothing_is_lost() -> None:
    result = compare(BEFORE, replace(BEFORE, version="7.2", export=NEW))
    assert result.problems == []
    assert {(c.count, c.menu, c.what) for c in result.changes} == {
        (2, "/ip route add", "no longer lists suppress-hw-offload=no"),
        (1, "/ip dhcp-client add", "now has name=wan"),
        (
            1,
            "/ip ssh set",
            "no longer lists always-allow-password-login=yes; now has password-authentication=yes",
        ),
    }


def test_the_same_config_is_no_change() -> None:
    result = compare(BEFORE, BEFORE)
    assert (result.changes, result.problems) == ([], [])


def test_everything_lost_is_named() -> None:
    export = OLD.replace('/routing filter rule add chain=in rule="accept;"\n', "")
    links = {"hub--far": {"hub": DOWN, "far": DOWN}}
    result = compare(BEFORE, Snapshot("7.2", export, 1, links, {"far": set()}))
    assert result.problems == [
        'config /routing filter rule add chain=in rule="accept;"',
        "link hub--far",
        "route to 10.0.0.0/24 on far",
        "stability: RouterOS logged a service malfunction",
    ]


def test_a_link_that_was_already_down_is_not_blamed_on_the_upgrade() -> None:
    down = replace(BEFORE, links={"hub--far": {"hub": DOWN, "far": DOWN}})
    assert compare(down, down).problems == []


def test_another_path_is_not_a_lost_route() -> None:
    after = replace(BEFORE, routes={"far": {("10.0.0.0/24", "b")}})
    assert compare(BEFORE, after).problems == []


def test_quoted_values_stay_whole() -> None:
    assert entries('/a b add comment="x y" rule="if (a) { \\"q\\" }"\n/a\nset z=1\n') == [
        ("/a b add", 'comment="x y" rule="if (a) { \\"q\\" }"'),
        ("/a set", "z=1"),
    ]
