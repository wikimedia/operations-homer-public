"""Nokia SR-Linux module for /interface related configuration."""

import re
from collections import defaultdict
from ipaddress import ip_interface
from typing import Any, Iterator

from . import BaseNokiaRpc, NokiaRpc

NOKIA_BREAKOUT_REGEXP = r"^ethernet-1/\d+/\d+$"

NOKIA_PORT_BLOCKS = [
    (1, 2, 3, 6),
    (4, 5, 7, 9),
    (8, 10, 11, 12),
    (13, 14, 15, 18),
    (16, 17, 19, 21),
    (20, 22, 23, 24),
    (25, 26, 27, 30),
    (28, 29, 31, 33),
    (32, 34, 35, 36),
    (37, 38, 39, 42),
    (40, 41, 43, 45),
    (44, 46, 47, 48),
]


class SrlInterface(BaseNokiaRpc):

    _methods = ["srl_interface"]

    def srl_interface(self) -> Iterator[NokiaRpc]:
        """Returns commands to individually replace all /interface configuration in a Nokia format."""
        yield NokiaRpc(path="/interface", action="delete")
        hostname = self._data["metadata"]["netbox_object"].name
        interfaces: list[dict[str, Any]] = []
        sub_ints: dict[str, Any] = defaultdict(dict)
        breakout_ports: dict[str, int] = {}
        for int_name, int_data in self._data["netbox"]["device_plugin"]["device_interfaces"].items():
            # If it's a sub-interface just record for later and continue
            if int_data["type"] == "virtual" and int_data["parent"]:
                parent = int_data["parent"]["name"]
                sub_ints[parent][int_name] = int_data
                continue

            if re.match(NOKIA_BREAKOUT_REGEXP, int_name):
                breakout_port_name = "/".join(int_name.split("/")[0:-1])
                breakout_port_speed = int(int_data["type"].split("gbase")[0])
                breakout_ports[breakout_port_name] = breakout_port_speed

            srl_int = self.get_srl_base_int(int_name, int_data)
            # Access interface
            if int_data["mode"] == "access":
                srl_int.update(get_srl_access_int(int_data, hostname))
            # Trunk interface
            if int_data["mode"] == "tagged":
                srl_int.update(get_srl_trunk_int(int_data, hostname))
            # Routed interface
            if int_data["ip_addresses"]:
                srl_int["subinterface"] = [get_srl_routed_subint(0, int_data, self._data)]

            interfaces.append(
                {
                    "path": f"/interface[name={int_name}]",
                    "value": srl_int,
                }
            )

        # Now loop over the interfaces, add subints to parents and configure breakouts
        for interface in interfaces:
            int_name = interface["value"]["name"]
            if int_name in sub_ints:
                parent_name = interface["value"]["name"]
                if parent_name.startswith("ethernet-1"):
                    interface["value"]["vlan-tagging"] = True
                if "subinterface" not in interface["value"]:
                    # No L2 sub-ints are already defined
                    interface["value"]["subinterface"] = []
                interface["value"]["subinterface"].extend(get_srl_l3_subints(sub_ints[parent_name], self._data))
            if int_name in breakout_ports:
                # Hard-coding as 4 for now, we can revisit if we ever use 8x25 on 200G etc
                interface["value"]["description"] = f"4x{breakout_ports[int_name]}G breakout no-mon"
                interface["value"]["breakout-mode"] = {
                    "num-breakout-ports": "4",
                    "breakout-port-speed": f"{breakout_ports[int_name]}G",
                }

        for interface in interfaces:
            yield NokiaRpc(path=interface["path"], config=interface["value"])

    def get_srl_base_int(self, int_name: str, int_data: dict) -> dict:
        """Gets common base interface dict"""
        base_int: dict[str, Any] = {
            "name": int_name,
            "admin-state": "enable" if int_data["enabled"] else "disable",
        }
        # If the port is disabled - T409178
        # check if there are enabled ports in the same group
        # to set the disabled one at the same speed, ignore breakout ports
        if (
            not int_data["enabled"]
            and self._data["metadata"]["type"] == "7220-ixr-d2l"
            and not re.match(NOKIA_BREAKOUT_REGEXP, int_name)
        ):
            port_block_speed = self._get_port_block_speed(int_name)
            if port_block_speed:
                # That shouldn't conflict with the LACP base_int["ethernet"]
                base_int["ethernet"] = {"port-speed": f"{port_block_speed}G"}

        if int_data["description"]:
            base_int["description"] = int_data["description"]

        # For members of a LAG
        if int_data["lag"]:
            base_int["ethernet"] = {"aggregate-id": int_data["lag"]["name"]}
        # For the LAG interface itself
        if int_data["type"] == "lag":
            local_lag_id = int(int_name[-1])
            base_int["lag"] = {
                "lag-type": "lacp",
                "lacp": {
                    "interval": "FAST",
                    "lacp-mode": "ACTIVE",
                    "admin-key": 100 + local_lag_id,
                    "system-id-mac": f"00:00:00:00:00:1{local_lag_id}",
                    "system-priority": 100 + local_lag_id,
                },
            }

        # 100G Ports need FEC set in some cases
        if int_data["enabled"] and int_data["connected_endpoints"] and int_data["type"].startswith("100gbase"):
            # For v24 we set the mode on Juniper-facing ports
            if (
                int(self._data["srlinux_version"].split(".")[0]) == 24
                and int_data["connected_endpoints"][0]["__typename"] == "InterfaceType"
                and int_data["connected_endpoints"][0]["device"]["role"]["slug"] == "asw"
                and int_data["connected_endpoints"][0]["device"]["device_type"]["manufacturer"]["slug"] == "juniper"
            ):
                base_int["transceiver"] = {"forward-error-correction": "rs-528"}
            # For v25 we need to set it on all 100G ports so it is compatible with the v24 default
            elif int(self._data["srlinux_version"].split(".")[0]) >= 25:
                base_int["ethernet"] = {"forward-error-correction": {"fec-option": "rs-528"}}

        return base_int

    def _get_port_block_speed(self, int_name: str) -> int:
        """Return the speed of the active ports in the same group."""
        port_number = int(int_name.split(":")[0].split("/")[-1])
        neighbors_ports = []
        for block in NOKIA_PORT_BLOCKS:
            if port_number in block:
                neighbors_ports = [port for port in block if port != port_number]
                break
        device_interfaces = self._data["netbox"]["device_plugin"]["device_interfaces"]
        int_type = ""
        for port in neighbors_ports:
            if f"ethernet-1/{port}" in device_interfaces and device_interfaces[f"ethernet-1/{port}"]["enabled"]:
                int_type = device_interfaces[f"ethernet-1/{port}"]["type"]
                break
        if not int_type:
            return 0
        elif int_type.startswith("1000base"):
            return 10
        else:
            return int(int_type.split("gbase")[0])


def get_srl_access_int(int_data: dict, hostname: str) -> dict:
    """Returns dict elements for untagged access interface"""
    access_int: dict[str, Any] = {
        "vlan-tagging": False,
        "subinterface": [
            {
                "index": int_data["untagged_vlan"]["vid"],
                "type": "bridged",
                "description": int_data["untagged_vlan"]["name"],
                "admin-state": "enable",
            }
        ],
    }
    if not hostname.startswith("ssw") and not int_data["type"] == "lag":
        access_int["sflow"] = {"admin-state": "enable"}
    return access_int


def get_srl_trunk_int(int_data: dict, hostname: str) -> dict:
    """Returns dict elements for tagged trunk interface"""
    trunk_int: dict[str, Any] = {
        "vlan-tagging": True,
        "subinterface": [],
    }
    if not hostname.startswith("ssw") and not int_data["type"] == "lag":
        trunk_int["sflow"] = {"admin-state": "enable"}
    for tagged_vlan in int_data["tagged_vlans"]:
        trunk_int["subinterface"].append(
            {
                "index": tagged_vlan["vid"],
                "type": "bridged",
                "description": tagged_vlan["name"],
                "admin-state": "enable",
                "vlan": {"encap": {"single-tagged": {"vlan-id": tagged_vlan["vid"]}}},
            }
        )
    if int_data["untagged_vlan"]:
        trunk_int["subinterface"].append(
            {
                "index": int_data["untagged_vlan"]["vid"],
                "type": "bridged",
                "description": int_data["untagged_vlan"]["name"],
                "admin-state": "enable",
                "vlan": {"encap": {"untagged": {}}},
            }
        )
    return trunk_int


def get_srl_l3_subints(interface_subs: dict, data: dict) -> list:
    """Generates list with all routed sub-int configs for a parent"""
    subinterfaces = []
    for subint_name, subint_data in interface_subs.items():
        subint_index = int(subint_name.split(".")[-1])
        subint_conf = get_srl_routed_subint(subint_index, subint_data, data)
        if subint_data["parent"]["name"].startswith(("ethernet-1", "lag")):
            subint_conf["vlan"] = {"encap": {"single-tagged": {"vlan-id": subint_index}}}
        subinterfaces.append(subint_conf)
    return subinterfaces


def get_srl_routed_subint(index, int_data: dict, data: dict) -> dict:
    """Gets config block for a single routed sub-interface"""
    subint = {"index": index, "admin-state": "enable"}

    # Check based on roles set on the interface IPs if this is anycast gw
    anycast_gw = ""
    if any(int_addr["role"] == "anycast" for int_addr in int_data["ip_addresses"]):
        # Set static MAC to avoid potential clash with VRRP MAC on same subnet during migrations
        vid = f"{index:04d}"
        subint["anycast-gw"] = {"anycast-gw-mac": f"12:00:00:00:{vid[:2]}:{vid[2:]}"}
        if any(int_addr["role"] != "anycast" for int_addr in int_data["ip_addresses"]):
            anycast_gw = "dual"
        else:
            anycast_gw = "single"

    # Now add each address defined for the int
    for int_addr in int_data["ip_addresses"]:
        address_fam = f"ipv{int_addr['family']['value']}"
        # Add the address-fam block to the subinterface if needed:
        if address_fam not in subint:
            subint[address_fam] = {"admin-state": "enable", "address": []}
            # If it is an IRB interface and we run EVPN, configure ARP/ND export to EVPN
            if int_data["name"].startswith("irb") and data["evpn"]:
                subint[address_fam].update(get_irb_evpn_conf(address_fam))

        # Enable DHCP Relay and IPv6 RA generation on irb sub-interfaces
        if int_data["name"].startswith("irb"):
            if address_fam == "ipv4" and int_addr["role"] != "anycast":
                subint[address_fam]["dhcp-relay"] = {
                    "gi-address": int_addr["address"].split("/")[0],
                    "use-gi-addr-as-src-ip-addr": True,
                    "network-instance": data["loopbacks"]["external"]["vrf"],
                    "option": ["circuit-id"],
                    "server": [data["dhcp_server"]["ip"].compressed],
                }
            if address_fam == "ipv6" and "router-advertisement" not in subint[address_fam]:
                prefix = ip_interface(int_addr["address"]).network
                subint[address_fam]["router-advertisement"] = {
                    "router-role": {
                        "admin-state": "enable",
                        "min-advertisement-interval": 30,
                        "router-lifetime": 600,
                        "prefix": [{"ipv6-prefix": prefix.with_prefixlen}],
                    }
                }

        # Now add the current IP to the address fam block for this subint
        subint[address_fam]["address"].append({"ip-prefix": int_addr["address"]})
        # On anycast GW set the flags we need for the address
        if int_addr["role"] == "anycast":
            subint[address_fam]["address"][-1]["anycast-gw"] = True
        if (int_addr["role"] != "anycast" and anycast_gw) or anycast_gw == "single":
            subint[address_fam]["address"][-1]["primary"] = [None]

        # Add description for non-default subints if present in Netbox data
        if int_data["description"] and index != 0:
            subint["description"] = int_data["description"]

    return subint


def get_irb_evpn_conf(address_fam: str) -> dict:
    """Return dict with ARP -> EVPN route export and timeout settings for irb address fam block"""
    irb_evpn_conf = {}
    arp_route_conf: dict[str, Any] = {
        "host-route": {"populate": [{"route-type": "dynamic"}]},
        "evpn": {"advertise": [{"route-type": "dynamic"}]},
    }
    if address_fam == "ipv4":
        irb_evpn_conf["arp"] = arp_route_conf
        irb_evpn_conf["arp"]["learn-unsolicited"] = True
        irb_evpn_conf["arp"]["timeout"] = 600
    else:
        irb_evpn_conf["neighbor-discovery"] = arp_route_conf
        irb_evpn_conf["neighbor-discovery"]["learn-unsolicited"] = "global"
        irb_evpn_conf["neighbor-discovery"]["stale-time"] = 600
    return irb_evpn_conf
