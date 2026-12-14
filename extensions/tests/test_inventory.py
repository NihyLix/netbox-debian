"""Tests isolés 2.1, sans token, accès au système de l'hôte ni réseau sortant."""

import contextlib
import csv
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import catalog
import common
import endpoints
import guests
import observations
import probes
import scope
import timing
import workflow


class Inventory(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        self.cfg = self.d / "inventory.toml"
        self.cfg.write_text(catalog.TEMPLATE.read_text())
        self.start(
            patch.object(catalog, "secure", side_effect=lambda path: Path(path).read_text().strip())
        )
        self.c = catalog.read(self.cfg)
        self.cluster = dict(name="lab", nodes=["one"])
        self.site = scope.configure(
            dict(proxbox=True, discovery_enabled=False, sync=dict(enabled=True))
        )
        self.site.update(
            limits=dict(workers=1), categories=["ip", "disks"], host_networks={}, fabric=[]
        )

    def start(self, p):
        self.addCleanup(p.stop)
        return p.start()

    def test_lab_model(self):
        path = common.ROOT / "config"
        for a, b in (("prefixes", "csv"), ("switch-a", "json"), ("switch-b", "json")):
            (self.d / (a + "." + b)).write_bytes((path / (a + ".example." + b)).read_bytes())
        self.cfg.write_text(
            (path / "inventory.lab.toml")
            .read_text()
            .replace("/etc/netbox-integrations", str(self.d))
        )
        c = catalog.read(self.cfg)
        catalog.check_sources(c)
        r = observations.gather(c, [], [], ["devices"])
        self.assertEqual(len(c["subnet"]), 5)
        self.assertEqual(len(r["devices"]), 2)
        self.assertEqual(next(probes.edges(r["neighbors"]))["confidence"], "confirmé")
        self.assertEqual(r["devices"][0]["ports"]["eth1"]["speed"], 1000000)
        self.assertEqual(probes.context(c, dict(bridge="br-a", vid=28))["vrf"], "global")

    def test_configuration_rejected(self):
        for text, reason in [
            ("enabled = [", "syntaxe"),
            ('workers="1"', "type"),
            ("extra=1", "inconnu"),
            ('[[subnet]]\nvrf="global"\nprefix="192.0.2.1/24"', "CIDR"),
            ('[[context]]\nbridge="x"\nvrf="absent"', "vrf"),
            ('csv="relative"', "chemin"),
            ("[[priority]]", "vide"),
            ('[[vlan]]\nvid=4095\nname="x"\nsite=1', "hors plage"),
        ]:
            with self.subTest(text=text):
                self.cfg.write_text(("" if text.startswith("enabled") else "enabled=[]\n") + text)
                with self.assertRaisesRegex(common.Failure, reason):
                    catalog.read(self.cfg)

    def test_migration(self):
        self.cfg.unlink()
        with patch.object(catalog, "FILE", self.cfg):
            self.assertEqual(catalog.migrate()["enabled"], [])
            self.cfg.write_text('enabled=["ip"]\n# local')
            self.assertEqual(catalog.migrate()["enabled"], ["ip"])
            self.assertEqual(self.cfg.read_text(), 'enabled=["ip"]\n# local')

    def test_v2_typo(self):
        conf = (
            (common.ROOT / "config/site.example.toml")
            .read_text()
            .replace("/etc/netbox-integrations/pve.secret", str(self.cfg))
            .replace("/etc/ssl/certs/ca-certificates.crt", str(self.cfg))
        )
        f = self.d / "site.toml"
        with patch.object(catalog, "ETC", self.d):
            f.write_text(conf)
            catalog.site_check()
            f.write_text(conf + 'pve_tls="strict"\n')
            with self.assertRaisesRegex(common.Failure, "mal placé"):
                catalog.site_check()

    def test_units_and_slots(self):
        self.assertEqual(probes.size_bytes("1.5G"), 1610612736)
        self.assertEqual(probes.size_bytes("4096"), 4096)
        self.assertIsNone(probes.size_bytes("unknown"))
        data = probes.drives(
            dict(
                scsi1="ceph:a,ssd=1,size=2G,serial=lab%20s",
                sata2="a:b,size=4G",
                ide2="a:iso/a.iso,media=cdrom",
                virtio2="pool:d,size=5M",
                efidisk0="p:e",
                tpmstate0="p:t",
                unused1="a:b",
                ide0="a:cloudinit",
                snapstate="x",
            ),
            "qemu",
        )
        self.assertEqual(
            set(d["class"] for d in data.values()),
            {"data", "cdrom", "efi", "tpm", "cloudinit", "unused"},
        )
        self.assertEqual(data["scsi1"]["serial"], "lab s")
        self.assertEqual(len(data), 8)
        d = probes.drives(
            dict(rootfs="file=pool:x,size=16G", mp0="/host,mp=/share", mp1="store:t,size=1T"), "lxc"
        )
        self.assertEqual(d["mp0"]["class"], "bind")
        self.assertEqual(d["mp1"]["bytes"], 2**40)

    def read_guest(self, kind, status, agent):
        r = dict(type=kind, vmid=123, node="one", name="test", status=status)
        conf = dict(
            name="test",
            hostname="test",
            agent=1,
            net0="virtio=02:00:00:31:00:01,bridge=br-a",
            ipconfig0="ip=192.0.2.10/24,gw=192.0.2.1",
        )
        if kind == "lxc":
            conf["net0"] = "name=eth0,hwaddr=02:00:00:31:00:01,ip=dhcp,bridge=br-a"
        with patch.object(guests, "pve_call", side_effect=[conf, agent]) as call:
            ret = guests.collect_one(self.site, r, self.cluster)
        return ret, call

    def test_agent_failure_and_offline(self):
        g, c = self.read_guest("qemu", "running", common.Failure("403"))
        self.assertIn("Agent invité indisponible", g["warnings"])
        self.assertEqual(g["nics"]["net0"]["addresses"], ["192.0.2.10/24"])
        g, c = self.read_guest("qemu", "stopped", None)
        self.assertEqual(c.call_count, 1)
        self.assertEqual(g["resources"]["status"], "offline")

    def test_dhcp_lxc(self):
        g, c = self.read_guest(
            "lxc",
            "running",
            [{"hwaddr": "02:00:00:31:00:01", "inet": "192.0.2.20/24", "inet6": "fe80::10/64"}],
        )
        self.assertTrue(c.call_args.args[1].endswith("/interfaces"))
        self.assertEqual(g["nics"]["eth0"]["addresses"], ["192.0.2.20/24"])

    def test_ambiguous_live_addresses(self):
        rows = [
            {"ip-address": a, "prefix": n}
            for a, n in [
                ("192.0.2.12", 25),
                ("2001:db8::1", 64),
                ("224.0.0.1", 24),
                ("0.0.0.0", 0),
                ("127.0.0.1", 8),
                ("fe80::1", 64),
            ]
        ]
        g, _ = self.read_guest(
            "qemu",
            "running",
            {
                "result": [
                    {
                        "hardware-address": "02:00:00:31:00:01",
                        "ip-addresses": rows + [{"ip-address": "192.0.2.13"}],
                    }
                ]
            },
        )
        n = g["nics"]["net0"]
        self.assertEqual(n["disputed"], ["192.0.2.10/24"])
        self.assertEqual(n["addresses"], ["192.0.2.10/24", "192.0.2.12/25", "2001:db8::1/64"])
        self.assertIn("Adresse courante sans masque, ignorée", g["warnings"])

    def test_corroboration(self):
        g, _ = self.read_guest("lxc", "stopped", None)
        n = g["nics"]["eth0"]
        for source in ["arp", "dhcp"]:
            f = self.d / source
            f.write_text(json.dumps([{"mac": n["mac"], "address": "192.0.2.33/25"}]))
            self.c["observation"].append(dict(file=str(f), source=source))
            observations.gather(self.c, [g], [], ["ip"])
            self.assertEqual(n["addresses"], [] if source == "arp" else ["192.0.2.33/25"])

    def test_missing_source(self):
        self.c["device"] = [dict(file=str(self.d / "absent"), key="a", name="a")]
        r = observations.gather(self.c, [], [], ["devices"])
        self.assertEqual(len(r["errors"]), 1)
        self.assertEqual(r["devices"], [])

    def test_neighbor_confidence(self):
        def link(a, b, t="lldp"):
            return dict(a=[a, "x"], b=[b, "x"], protocol=t)

        def levels(*items):
            return {e["confidence"] for e in probes.edges(items)}

        self.assertEqual(levels(link("a", "b")), {"probable"})
        self.assertEqual(levels(link("a", "b", "diode")), {"incertain"})
        self.assertEqual(levels(link("a", "b"), link("b", "a", "cdp")), {"confirmé"})
        self.assertEqual(levels(link("a", "b"), link("b", "a"), link("c", "b")), {"conflictuel"})

    def test_diode_feed(self):
        r = dict(key="a", name="a", serial="fake", feed="lab")
        event = dict(
            ts=int(time.time() * 1e9),
            state="OPEN",
            source="lab",
            facts=dict(device=dict(name="a", serial="fake", model="model")),
        )
        self.assertEqual(observations.diode(r, [event], 60)["model"], "model")
        for changed in (dict(source="unapproved"), dict(ts=1), dict(state="FAILED")):
            with self.assertRaises(common.Failure):
                observations.diode(r, [event | changed], 60)

    def test_retry_limits(self):
        c = dict(
            pve_user="demo",
            pve_token_name="demo",
            pve_host="pve.example.invalid",
            trust_file="",
            pve_secret_file="",
            limits={"attempts": 2},
        )
        for failure, count in [("HTTP 403", 1), ("HTTP 503", 2)]:
            with (
                patch.object(guests, "secure", return_value=""),
                patch.object(guests.time, "sleep"),
                patch.object(guests, "request", side_effect=common.Failure(failure)) as r,
            ):
                with self.assertRaises(common.Failure):
                    guests.pve_call(c, "/version")
                self.assertEqual(r.call_count, count)

    def test_selection_and_clock(self):
        a = dict(categories=["vm", "disks"], policy="test")
        c = dict(policy="test", last=dict(vm=1, disks=1))
        self.assertEqual(workflow.due(a, self.c, c, 301), ["vm"])
        self.assertEqual(workflow.due(a, self.c, c, 901), ["vm", "disks"])
        self.assertEqual(workflow.due(a, self.c, c | dict(retry=1000), 901), [])
        with self.assertRaises(common.Failure):
            workflow.categories(["vm"], "vm,cables")
        with self.assertRaises(common.Failure):
            workflow.categories([])

    def test_csv_injection(self):
        v = dict.fromkeys(
            [
                "categories",
                "guests",
                "observations",
                "existing",
                "changes",
                "conflicts",
                "ignored",
                "missing",
            ],
            [],
        )
        raw = workflow.csv_report(
            v | dict(conflicts=[" =formula", "+formula"], digest="a", policy="b")
        )
        self.assertTrue(next(csv.reader(io.StringIO(raw)))[1] == "clé")
        self.assertIn("' =formula", raw)
        self.assertIn("'+formula", raw)

    def test_schedule_and_scope(self):
        m = Mock(PREFIX="netbox-integrations-")
        m.GATE = self.d / "gate"
        m.recent_backup.return_value = True
        for label in ("AUTH", "PAUSE", "CLOCK", "REVIEW", "STATUS", "REPORT"):
            self.start(patch.object(workflow, label, self.d / label))
        self.start(
            patch.multiple(workflow, ETC=self.d, DATA=self.d, secure=lambda p: p.read_text())
        )
        self.start(patch.object(catalog, "read", return_value=self.c))
        self.start(patch.object(timing, "apply"))
        self.start(
            patch.object(
                endpoints,
                "health",
                side_effect=lambda c, s, o: o.update(cluster=self.cluster, rows=[]),
            )
        )
        self.start(
            patch.object(
                endpoints, "inventory_policy", return_value=({"netbox_cluster_id": 10}, "base")
            )
        )
        self.c["enabled"] = ["vm", "cables"]
        r = dict(
            guests=[],
            conflicts=[],
            ignored=[],
            missing=[],
            inventoried=[],
            sources={},
            changes=[],
            observations={},
            existing={},
            states={},
            categories=["vm"],
            digest="d",
            policy=workflow.stamp("base", self.c, ["vm"]),
        )
        batch = self.start(patch.object(endpoints, "batch", side_effect=lambda *args: dict(r)))
        with contextlib.redirect_stdout(io.StringIO()):
            workflow.run(m, self.site, SimpleNamespace(action="preview", only="vm", format="json"))
        with self.assertRaises(common.Failure):
            workflow.run(m, self.site, SimpleNamespace(action="authorize", hash="unknown"))
        workflow.run(m, self.site, SimpleNamespace(action="authorize", hash=r["policy"]))
        self.assertTrue(workflow.advanced())
        self.assertEqual(workflow.read(workflow.AUTH)["categories"], ["vm"])
        workflow.run(m, self.site, None, True)
        workflow.run(m, self.site, None, True)
        self.assertEqual(batch.call_count, 2)
        self.c["exclude_interfaces"] = ["eth1"]
        workflow.CLOCK.unlink()
        with self.assertRaisesRegex(common.Failure, "Politique"):
            workflow.run(m, self.site, None, True)
        self.assertEqual(batch.call_count, 2)
        workflow.early(m, SimpleNamespace(action="pause"))
        workflow.run(m, self.site, None, True)
        workflow.early(m, SimpleNamespace(action="revoke"))
        self.assertFalse(workflow.AUTH.exists())

    def test_sdn_and_node_projection(self):
        self.site.update(sdn=True, categories=["prefixes", "topology"])
        data = {
            "/nodes/one/network": [
                dict(iface="br-a", bridge_ports="eth0", bridge_vlan_aware=1, comments="non exporté")
            ],
            "/cluster/sdn/zones?running=1": [dict(zone="zone-a", type="vlan")],
            "/cluster/sdn/vnets?running=1": [dict(vnet="net-a", zone="zone-a", tag=17)],
            "/cluster/sdn/vnets/net-a/subnets?running=1": [
                dict(cidr="192.0.2.0/25", gateway="192.0.2.1")
            ],
        }
        with patch.object(guests, "pve_call", side_effect=lambda c, k: data[k]):
            _, failures = guests.collect(self.site, self.cluster, [])
        self.assertFalse(failures)
        self.assertNotIn("comments", self.site["host_networks"]["one"][0])
        self.assertEqual(self.site["fabric"][0]["networks"][0]["cidr"], "192.0.2.0/25")
