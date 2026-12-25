# ruff: noqa: E501 - exports are one command per line
"""Two fictional routers joined three ways: direct, through a switch, and by an old-style /32."""

HUB = r"""# model = RB5009UPr+S+
/interface bridge add name=bridge vlan-filtering=yes
/interface ethernet set [ find default-name=ether1 ] name=ether1-hub-ptp-relay-60 poe-out=forced-on
/interface ethernet set [ find default-name=ether2 ] name=ether2-sw-a
/interface ethernet set [ find default-name=ether3 ] name=ether3-sw-b
/interface ethernet set [ find default-name=ether4 ] name=ether4-metro
/interface wireguard add listen-port=51820 name=wg-far
/interface vlan add interface=bridge name=vlan21-peer-relay-05 vlan-id=21
/interface vlan add interface=ether4-metro name=ether4-metro.31 vlan-id=31
/interface vlan add interface=ether4-metro name=ether4-metro.32 vlan-id=32
/interface bonding add mode=802.3ad name=bond-sw slaves=ether2-sw-a,ether3-sw-b transmit-hash-policy=layer-2-and-3
/interface bridge port add bridge=bridge interface=bond-sw
/interface bridge vlan add bridge=bridge tagged=bridge,bond-sw vlan-ids=20-22
/interface ethernet switch set switch1 l3-hw-offloading=yes
/ip address add address=169.254.9.0/31 interface=ether1-hub-ptp-relay-60 network=169.254.9.0
/ip address add address=169.254.9.2 interface=vlan21-peer-relay-05 network=169.254.9.3
/ip address add address=169.254.9.4/31 interface=ether4-metro.31 network=169.254.9.4
/ip address add address=169.254.9.6/31 interface=ether4-metro.32 network=169.254.9.6
/ip address add address=169.254.9.8/31 interface=wg-far network=169.254.9.8
/routing filter rule add chain=out rule="if (dst in 192.0.2.0/24) {\
    \n accept; }"
"""

RELAY = """# model = CRS318-16P-2S+
/interface bridge add name=bridge vlan-filtering=yes
/interface ethernet set [ find default-name=ether1 ] disabled=yes name=ether1-spare
/interface ethernet set [ find default-name=sfp-sfpplus1 ] name=sfp1-relay-ptp-hub-60
/interface ethernet set [ find default-name=ether5 ] name=ether5-relay-ptp-hub-05
/interface vlan add interface=bridge name=vlan40-peer-hub-60 vlan-id=40
/interface bridge port add bridge=bridge interface=ether1-spare pvid=40
/interface bridge port add bridge=bridge interface=sfp1-relay-ptp-hub-60 pvid=40
/interface bridge vlan add bridge=bridge tagged=bridge untagged=ether1-spare,sfp1-relay-ptp-hub-60 vlan-ids=40
/ip address add address=169.254.9.1/31 interface=vlan40-peer-hub-60 network=169.254.9.0
/ip address add address=169.254.9.3 interface=ether5-relay-ptp-hub-05 network=169.254.9.2
/ip address add address=169.254.9.9/31 interface=ether6 network=169.254.9.8
"""

METRO = """# model = RB5009UPr+S+
/interface vlan add interface=ether1 name=v31 vlan-id=31
/interface vlan add interface=ether1 name=v32 vlan-id=32
/ip address add address=169.254.9.5/31 interface=v31 network=169.254.9.4
/ip address add address=169.254.9.7/31 interface=v32 network=169.254.9.6
/ip address add address=169.254.9.1/31 disabled=yes interface=ether2 network=169.254.9.0
"""
