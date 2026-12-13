from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined


ROOT = Path(__file__).resolve().parents[1]


class EarthquakePilotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = Environment(
            loader=FileSystemLoader(str(ROOT / "roles/config-earthquake/templates")),
            trim_blocks=True,
            undefined=StrictUndefined,
        )
        self.env.filters.update(
            to_json=json.dumps, to_nice_json=json.dumps,
            bool=lambda value: str(value).lower() in {"true", "yes", "on", "1"},
            regex_replace=lambda value, pattern, replacement: re.sub(pattern, replacement, value),
        )
        self.data = {
            "inventory_hostname": "hkg-01",
            "node_group": "nodes",
            "node_prefix": "node_",
            "dn42_prefix": "dn42_",
            "earthquake_announce_iris": False,
            "earthquake_mesh_dns": {"ipv4": "172.21.111.100", "ipv6": "fd42:1::53"},
            "node_rr_prefix": "node_rr_",
            "groups": {"nodes": ["rr-01", "hkg-01"], "route_reflector": ["rr-01"]},
            "hostvars": {"rr-01": {"ownip6": "fd42:1::1"}},
            "asn": "4242421023",
            "ownip": "172.21.111.66",
            "ownip6": "fd42:1::2",
            "earthquake_table": 400,
            "earthquake_reject_ipv4": {},
            "earthquake_public_interface": "eth0",
            "earthquake_networks4": ["172.21.111.64/26"],
            "earthquake_networks6": ["fd42:1::/48"],
            "earthquake_registry": {
                "roas": [{"prefix": "172.20.2.0/24", "maxLength": 28, "asn": "AS4242421111"}],
                "metadata": {"valid": 1893456000},
            },
            "earthquake_peers": [
                {"name": "dn42_1111", "bgp": {"asn": 4242421111}, "wg": {"peer6": "fe80::1", "psk": "private-placeholder"}},
                {"name": "dn42_2222", "bgp": {"asn": 4242422222}, "wg": {"peer6": "fe80::1", "peer4": "172.20.3.1"}},
                {"name": "dn42_3333", "bgp": {"asn": 4242423333}, "wg": {"peer6": "fd42:3::3"}},
            ],
        }

    def render(self, name: str) -> str:
        return self.env.get_template(name).render(**self.data)

    def test_scoped_neighbors_and_direct_next_hops(self) -> None:
        text = self.render("earthquake.json.j2")
        self.assertNotIn("private-placeholder", text)
        config = json.loads(text)
        bgp = config["bgp"]
        self.assertEqual(
            [p["address"] for p in bgp["peers"]],
            ["[fe80::1%dn42_1111]:179", "[fe80::1%dn42_2222]:179", "[fd42:3::3]:179", "[fd42:1::1]:179"],
        )
        routes = {(r["prefix"], r["interface"]) for r in bgp["next_hop_routes"]}
        self.assertEqual(routes, {
            ("fe80::1/128", "dn42_1111"), ("fe80::1/128", "dn42_2222"),
            ("172.20.3.1/32", "dn42_2222"), ("fd42:3::3/128", "dn42_3333"),
            ("fe80::/64", "dn42_3333"),
        })
        self.assertEqual(config["dataplane"]["learned_route_interfaces"], ["dn42_1111", "dn42_2222", "dn42_3333"])

    def test_import_only_and_registry_validation(self) -> None:
        config = json.loads(self.render("earthquake.json.j2"))
        bgp = config["bgp"]
        self.assertEqual(config["api"]["listen_addr"], "127.0.0.1:8080")
        self.assertFalse(bgp["accept_dynamic_peers"])
        self.assertEqual(config["services"], [])
        self.data["earthquake_announce_iris"] = "false"
        self.assertEqual(json.loads(self.render("earthquake.json.j2"))["services"], [])
        self.assertEqual(bgp["rpki_vrps"], [{"prefix": "172.20.2.0/24", "max_length": 28, "asn": 4242421111}])
        for peer in bgp["peers"]:
            self.assertEqual(peer["export_policy"], [])
            if peer["peer_as"] == int(self.data["asn"]):
                self.assertEqual(peer["import_policy"], [])
            else:
                self.assertEqual(peer["dn42"]["local_prefixes"], ["172.21.111.64/26", "fd42:1::/48"])
                self.assertEqual([rule["origin_validation"] for rule in peer["import_policy"]], ["valid", "valid"])

    def test_mesh_checks_gate_only_local_prefixes(self) -> None:
        self.data["earthquake_announce_iris"] = True
        self.data["earthquake_networks4"].append("172.23.41.80/28")
        self.data["earthquake_networks6"].append("fd32:3940:2738::/48")
        config = json.loads(self.render("earthquake.json.j2"))
        self.assertFalse(config["bgp"]["accept_dynamic_peers"])
        self.assertEqual(len(config["services"]), 1)
        service = config["services"][0]
        self.assertEqual(service["id"], "iris-mesh")
        permitted = self.data["earthquake_networks4"] + self.data["earthquake_networks6"]
        self.assertEqual(service["prefixes"], permitted)
        self.assertFalse(service["manage_dataplane_vip"])
        self.assertEqual((service["rise"], service["fall"]), (3, 1))
        probe = service["probe"]
        self.assertEqual((probe["type"], probe["min_healthy"]), ("composite", 2))
        self.assertTrue(probe["fail_closed"])
        self.assertEqual((probe["interval_ms"], probe["timeout_ms"]), (5000, 3000))
        self.assertEqual(
            [(c["required"], c["probe"]["type"], c["probe"]["target"]) for c in probe["checks"]],
            [(True, "tcp", "172.21.111.100:53"), (True, "tcp", "[fd42:1::53]:53")],
        )
        for peer in config["bgp"]["peers"]:
            if peer["peer_as"] == int(self.data["asn"]):
                self.assertEqual((peer["import_policy"], peer["export_policy"]), ([], []))
                continue
            self.assertEqual(peer["dn42"]["local_prefixes"], permitted)
            self.assertEqual(peer["export_policy"], [
                {"family": {"afi": afi, "safi": 1}, "action": "permit", "local_only": True,
                 "prefixes": self.data[f"earthquake_networks{ip}"]}
                for afi, ip in [(1, 4), (2, 6)]
            ])
        firewall = self.render("earthquake.nft.j2")
        for family, addr in (("ip", "172.21.111.100"), ("ip6", "fd42:1::53")):
            self.assertIn(f'oifname != "node_*" {family} daddr {addr} tcp dport 53 reject', firewall)

    def test_control_endpoints_and_service_expiry(self) -> None:
        unit = self.render("earthquake.service.j2")
        self.assertIn("/usr/local/sbin/eqd -config /etc/earthquake/config.json", unit)
        self.assertIn(' -lt 1893456000', unit)
        self.assertIn('/usr/bin/timeout --foreground', unit)
        babel = self.render("babeld.conf.j2")
        self.assertIn("local-path-readwrite /run/babeld/control.sock", babel)
        self.assertNotIn("local-port", babel)
        dropin = self.render("babeld.service.conf.j2")
        for line in ["RuntimeDirectory=babeld", "RuntimeDirectoryMode=0700", "UMask=0077"]:
            self.assertIn(line, dropin)

    def test_specific_path_exclusion_preserves_other_valid_imports(self) -> None:
        self.data["earthquake_reject_ipv4"] = {"4242421111": ["172.20.0.53/32"]}
        peers = json.loads(self.render("earthquake.json.j2"))["bgp"]["peers"]
        rules = peers[0]["import_policy"]
        self.assertEqual(rules[0], {"family": {"afi": 1, "safi": 1}, "action": "deny", "prefixes": ["172.20.0.53/32"]})
        self.assertEqual(rules[1:], peers[1]["import_policy"])
        self.assertEqual(len(rules), 3)

    def test_connected_peers_override_covering_learned_routes(self) -> None:
        self.data["peers"] = self.data["earthquake_peers"] + [{"removed": True, "wg": {"peer6": "fd00::3"}}]
        unit = self.render("earthquake-network.service.j2")
        for network in self.data["earthquake_networks4"] + self.data["earthquake_networks6"]:
            self.assertIn(f"rule add pref 10380 to {network} lookup main", unit)
            self.assertIn(f"rule del pref 10380 to {network} lookup main", unit)
        for host in ["172.20.3.1/32", "fd42:3::3/128"]:
            self.assertIn(f"rule add pref 10390 to {host} lookup main", unit)
            self.assertIn(f"rule del pref 10390 to {host} lookup main", unit)
        self.assertNotIn("fe80::1", unit)
        self.assertNotIn("fd00::3", unit)
        self.assertIn("rule add pref 10400 to 172.20.0.0/14 lookup 400", unit)
        self.assertIn("rule add pref 10400 to fd00::/8 lookup 400", unit)

    def test_babel_only_advertises_local_node_addresses(self) -> None:
        lines = self.render("babeld.conf.j2").splitlines()
        self.assertEqual([line for line in lines if line.startswith("interface ")], ["interface node_rr_01"])
        self.assertEqual([line for line in lines if line.startswith("redistribute ")], [
            "redistribute local ip 172.21.111.66/32 allow",
            "redistribute local ip fd42:1::2/128 allow",
            "redistribute deny",
        ])
        for direction in ("in", "out", "install"):
            self.assertIn(f"{direction} deny", lines)

    def test_failed_dns_passive_mode_is_opt_in(self) -> None:
        tasks = yaml.safe_load((ROOT / "roles/config-wireguard/tasks/dn42.yaml").read_text())
        expr = next(task["ansible.builtin.set_fact"]["wg_dn42_peers_configure"]
                    for task in tasks if task["name"] == "Handle DN42 peers with unresolvable endpoints")
        self.env.filters["combine"] = lambda item, extra: {**item, **extra}
        select = self.env.compile_expression(expr.strip()[2:-2].strip())
        good = {"name": "up", "endpoint": "example.org:20000"}
        failed = {"name": "offline", "endpoint": "invalid.example:20000", "port": 25000}
        args = {"wg_dn42_peers_configure": [good, failed], "wireguard_endpoint_failed_peers": ["offline"]}
        self.assertEqual(select(**args), [good])
        self.assertEqual(select(**args, wireguard_passive_on_dns_failure=True), [good, {**failed, "endpoint": None}])


if __name__ == "__main__":
    unittest.main()
