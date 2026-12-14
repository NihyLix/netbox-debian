"""Régressions 2.0, sans installation système et sans accès réseau."""

import base64
import hashlib
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import common
import components
import endpoints
import guests
import manager
import render
import scope
import timing
import versions


class Evolution(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.d = Path(temp.name)
        self.c = tomllib.loads((ROOT / "config/site.example.toml").read_text())
        self.c.pop("guests", None)
        self.c["sync"]["enabled"] = True
        self.c = scope.configure(self.c)

    def test_auto_and_exclusions(self):
        c = self.c
        self.assertEqual(c["guests"], {})
        self.assertEqual(c["sync"]["mode"], "all")
        self.assertTrue(scope.selected(c, "311"))
        c["sync"].update(exclude_ids=[311], exclude_ranges=["400-450"], exclude_tags=["lab"])
        self.assertFalse(scope.selected(c, "311"))
        self.assertFalse(scope.selected(c, 450))
        self.assertFalse(scope.selected(c, "310", "tag;lab"))
        c["sync"].update(mode="list", ids=[300, 311])
        self.assertTrue(scope.selected(c, 300))
        self.assertFalse(scope.selected(c, 311))
        self.assertFalse(scope.selected(c, 320))
        c["sync"].update(mode="ranges", ranges=["200-400"])
        self.assertTrue(scope.selected(c, 320))
        self.assertFalse(scope.selected(c, 400))
        c["sync"]["ranges"] = ["400-390"]
        with self.assertRaises(common.Failure):
            scope.configure(c)

    def test_manual_legacy(self):
        self.c.pop("sync")
        self.c.update(guests={"201": 42})
        scope.configure(self.c)
        self.assertFalse(self.c["sync"]["enabled"])
        self.assertTrue(scope.selected(self.c, "201"))
        self.assertFalse(scope.selected(self.c, "202"))

    def test_scope_closed(self):
        self.c["sync"]["exclude_tag"] = ["typo"]
        with self.assertRaises(common.Failure):
            scope.configure(self.c)

    def test_network_filters(self):
        d = self.c["discovery"]
        d.update(
            ip=["192.0.2.0/29"],
            snmp=["192.0.2.3", "192.0.2.5"],
            allowed=["192.0.2.0/28"],
            exclude=["192.0.2.0/30"],
            ip_minutes=15,
            snmp_minutes=360,
        )
        policies = render.policies(self.c)["orb"]["policies"]
        self.assertEqual(
            policies["network_discovery"]["inventaire"]["config"]["schedule"], "*/15 * * * *"
        )
        self.assertEqual(scope.targets(d, "ip"), ["192.0.2.4/30"])
        self.assertEqual(scope.targets(d, "snmp"), ["192.0.2.5"])
        d["exclude"] = ["192.0.2.0/28"]
        self.assertEqual(render.policies(self.c)["orb"]["policies"], {})
        d["ip"] = ["198.51.100.0/26"]
        with self.assertRaises(common.Failure):
            render.policies(self.c)

    def test_sdn_and_ipv6(self):
        c = self.c
        c["sdn"] = True
        cluster = {"nodes": ["a"]}
        data = {
            "/nodes/a/lxc/201/config?current=1": {
                "hostname": "one",
                "net0": "name=eth0,hwaddr=02:00:00:00:00:11,ip6=2001:db8::10/64,bridge=test-vnet,tag=7",
            },
            "/cluster/sdn/zones?running=1": [{"zone": "z", "type": "vxlan"}],
            "/cluster/sdn/vnets?running=1": [{"vnet": "test-vnet", "zone": "z", "tag": 17000}],
        }
        with patch.object(guests, "pve_call", side_effect=lambda c, k: data[k]):
            items, failed = guests.collect(
                c, cluster, [{"type": "lxc", "node": "a", "vmid": 201, "name": "one"}]
            )
        self.assertFalse(failed)
        nic = items[0]["nics"]["eth0"]
        self.assertEqual(nic["sdn"]["vni"], 17000)
        self.assertEqual(nic["addresses"], ["2001:db8::10/64"])
        self.assertEqual(nic["tag"], "7")

    def test_cluster_auto(self):
        status = [{"type": "cluster", "name": "example", "quorate": 1}] + [
            {"type": "node", "name": n, "online": 1} for n in "abc"
        ]
        data = [{"version": "9.1"}, {"/": {"VM.Audit": 1, "Sys.Audit": 1}}, status]
        with patch.object(guests, "pve_call", side_effect=data):
            facts = guests.check_pve(self.c)
            self.assertEqual(facts["nodes"], list("abc"))
        status[1]["online"] = 0
        with patch.object(guests, "pve_call", side_effect=data):
            with self.assertRaises(common.Failure):
                guests.check_pve(self.c)

    def test_schedule(self):
        self.c["sync"]["every_minutes"] = 11
        m = Mock(UNITS=self.d)
        m.active.return_value = False
        with patch.object(timing, "ETC", self.d):
            timing.apply(m, self.c)
            self.assertIn(
                "OnUnitInactiveSec=11min",
                (self.d / "netbox-integrations-sync.timer.d/65-integrations.conf").read_text(),
            )
            m.ctl.reset_mock()
            timing.apply(m, self.c)
            m.ctl.assert_not_called()
            self.assertFalse((self.d / "sync.approved").exists())

    def test_policy_bound_to_cluster_and_scope(self):
        facts = {"name": "lab", "nodes": ["a"]}
        with (
            patch.object(endpoints, "worker", return_value={"id": 2}),
            patch.object(endpoints, "secure", return_value="{}"),
        ):
            _, p = endpoints.inventory_policy(self.c, facts)
            _, p2 = endpoints.inventory_policy(self.c, {**facts, "nodes": ["a", "b"]})
            self.c["sync"]["exclude_ids"] = [120]
            _, p3 = endpoints.inventory_policy(self.c, facts)
        self.assertEqual(len({p, p2, p3}), 3)

    def test_reject_unauthorized_policy_before_collection(self):
        def probe(c, s, src):
            src["cluster"] = {"name": "example", "nodes": ["a"]}
            src["rows"] = []

        with (
            patch.object(endpoints, "health", side_effect=probe),
            patch.object(endpoints, "secure", return_value="{}"),
            patch.object(endpoints, "worker", return_value={"id": 4}),
            patch.object(endpoints, "collect") as collect,
        ):
            with self.assertRaises(common.Failure):
                endpoints.inventory_action(self.c, {}, None, automatic=True)
            collect.assert_not_called()

    def test_targeted_plan(self):
        m = Mock()
        m.read_version.return_value = "4.7.7"
        m.selected.return_value = ["netbox_proxbox"]
        m.APP = self.d
        parts = dict(core="old", api="a", orb="o", images="d")
        old = dict(version="4.7.7", modules=m.selected.return_value, parts=parts, files={})
        for key in ("api", "orb"):
            self.assertEqual(components.plan(m, self.c, old, {**parts, key: "changed"}), {key})
        self.assertIsNone(components.plan(m, self.c, old, {**parts, "core": "new"}))
        self.assertEqual(components.plan(m, self.c, old, parts), set())

    def test_files_only_rollback(self):
        m = Mock()
        m.BACKUPS = self.d
        m.TX = self.d / "tx"
        m.TX.touch()
        m.digest_file.return_value = "ok"
        service = "netbox-integrations-api"
        rec = {
            "services": [service],
            "file": str(self.d / "components/a/config.tar"),
            "sha": "ok",
            "present": [],
            "api": None,
            "code": None,
        }
        with patch.object(components, "paths", return_value=[]):
            components.rollback(m, rec)
        self.assertFalse(m.TX.exists())
        m.pg_admin.assert_not_called()
        m.ctl.assert_any_call("start", service)

    def test_patch_qualification(self):
        raw = b"controlled"
        matrix = {"4.7.7": {"requirements": hashlib.sha256(raw).hexdigest()}}

        def metadata(data):
            return [
                {"tag_name": "v4.7.8", "draft": False, "prerelease": False},
                {"sha": "a" * 40},
                {"content": base64.b64encode(data).decode()},
            ]

        with patch.object(versions, "request", side_effect=metadata(b"other")):
            self.assertFalse(versions.qualify(matrix, "4.7.8", "4.7.7", False))
        with (
            patch.object(versions, "request", side_effect=metadata(raw)),
            patch.object(versions, "CACHE", self.d / "locks"),
        ):
            self.assertTrue(versions.qualify(matrix, "4.7.8", "4.7.7", True))
            self.assertEqual(matrix["4.7.8"]["lock"], "4.7.7")
        self.assertFalse(versions.qualify(matrix, "4.8.0", "4.7.7", True))

    def test_backend_delay(self):
        success = Mock(side_effect=[False, common.Failure("HTTP 503"), True])
        with patch.object(manager.time, "sleep") as pause:
            manager.wait_for("activation", success)
            self.assertEqual(pause.call_count, 2)

    def test_host_priority(self):
        script = (ROOT.parent / "netbox-debian.sh").read_text()
        block = script[script.index("site_value()") : script.index("detect_site()")]

        def detect(arg="", hostname="app.example.test", ips=("192.0.2.3",)):
            commands = "".join(f"echo '2: eth0 inet {ip}/24 scope global';" for ip in ips)
            sh = (
                "die(){ exit 1; }\nip(){ "
                + commands
                + " }\nhostname(){ echo "
                + hostname
                + '; }\ngetent(){ echo "192.0.2.3 STREAM x"; }\nconf='
                + str(self.d)
                + "\n"
                + block
                + "\ndetect_host "
                + arg
            )
            return subprocess.run(
                ["bash", "-c", sh], capture_output=True, stdin=subprocess.DEVNULL, text=True
            ).stdout.strip()

        self.assertEqual(detect(), "app.example.test")
        self.assertEqual(detect(hostname="short"), "192.0.2.3")
        self.assertEqual(detect(hostname="short", ips=("192.0.2.3", "192.0.2.5")), "")
        (self.d / "site.env").write_text("NETBOX_HOST=192.0.2.10\n")
        self.assertEqual(detect(), "192.0.2.10")
        self.assertEqual(detect("192.0.2.11"), "192.0.2.11")

    def test_hydra_temporary_and_permanent(self):
        sh = (ROOT / "templates/bootstrap-clients.sh").read_text()
        count = self.d / "calls"
        stub = f'''#!/bin/sh
echo call >>"{count}"
if [ "$(wc -l <"{count}")" = 1 ]; then echo 503; else echo 200; fi
'''
        p = self.d / "curl"
        p.write_text(stub)
        p.chmod(0o700)
        env = {"PATH": str(self.d) + ":/usr/bin:/bin"}
        cmd = ["/bin/sh", "-c", sh.replace("sleep 2", ":")]
        subprocess.run(cmd, check=True, env=env)
        self.assertEqual(len(count.read_text().splitlines()), 6)
        p.write_text("#!/bin/sh\nexit 60\n")
        bad = subprocess.run(cmd, capture_output=True, env=env)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn(b"permanente", bad.stderr)

    def test_intervals_and_exclusion_typos(self):
        d = self.c["discovery"]
        d["exlude"] = ["192.0.2.0/28"]
        with self.assertRaises(common.Failure):
            render.policies(self.c)
        del d["exlude"]
        d.update(ip=["192.0.2.1"], snmp=["192.0.2.3"], allowed=["192.0.2.0/28"], snmp_minutes=30)
        with self.assertRaises(common.Failure):
            render.policies(self.c)
        self.c["timers"]["renew_days"] = 7
        with self.assertRaises(common.Failure):
            scope.configure(self.c)

    def test_ledger_disappearance(self):
        facts = {"name": "lab", "nodes": ["a"]}
        g = {"id": "261", "identity": "fixture"}
        row = {"vmid": 261, "node": "a"}
        database = self.d / ("seen-" + common.digest(["lab", 2]) + ".json")

        def probe(c, s, src):
            src.update(cluster=facts, rows=[])

        def worker(cmd, p):
            return {"inventoried": [], "missing": p["missing"], "conflicts": p["failures"]}

        database.write_text('{"261":{"pk":20,"identity":"fixture"}}')
        with (
            patch.object(endpoints, "health", side_effect=probe),
            patch.object(
                endpoints, "inventory_policy", return_value=({"netbox_cluster_id": 2}, "policy")
            ),
            patch.object(endpoints, "DATA", self.d),
            patch.object(
                endpoints,
                "secure",
                side_effect=lambda p: "policy" if p.name == "sync.approved" else p.read_text(),
            ),
            patch.object(endpoints, "pve_call", return_value=[]),
            patch.object(endpoints, "collect", return_value=([], [])),
            patch.object(endpoints, "worker", side_effect=worker),
        ):
            out = endpoints.inventory_action(self.c, {}, None, True)
            self.assertEqual(out["missing"], ["261"])

            def probe2(c, s, src):
                src.update(cluster=facts, rows=[row])

            with (
                patch.object(endpoints, "health", side_effect=probe2),
                patch.object(endpoints, "collect", return_value=([g], [])),
                patch.object(endpoints, "pve_call", return_value=[row]),
            ):
                out = endpoints.inventory_action(self.c, {}, None, True)
                self.assertEqual(len(out["conflicts"]), 1)
                self.assertEqual(out["inventoried"], [])

    def test_backup_cache_invalidated_by_change(self):
        from types import SimpleNamespace

        folder = self.d / "20261214T000000Z-abcdefgh"
        folder.mkdir()
        for name in ("checksums.json", "netbox.dump", "files.tgz", "state.json"):
            (folder / name).write_text("ok")
            (folder / name).chmod(0o600)
        original = Path.lstat

        def owned(path):
            st = original(path)
            return SimpleNamespace(
                st_uid=0,
                **{
                    n: getattr(st, n)
                    for n in (
                        "st_mode",
                        "st_size",
                        "st_ino",
                        "st_dev",
                        "st_mtime_ns",
                        "st_ctime_ns",
                    )
                },
            )

        with (
            patch.object(manager, "BACKUPS", self.d),
            patch.object(manager, "DATA", self.d),
            patch.object(Path, "lstat", owned),
            patch.object(manager, "secure", side_effect=lambda p: p.read_text()),
            patch.object(manager, "verify_backup", return_value={"enabled": True}) as verify,
        ):
            self.assertTrue(manager.recent_backup())
            self.assertTrue(manager.recent_backup())
            verify.assert_called_once_with(folder)
            (folder / "netbox.dump").write_text("altered")
            verify.side_effect = common.Failure("Archive altérée")
            with self.assertRaises(common.Failure):
                manager.recent_backup()
            with patch.object(
                manager.time, "time", return_value=folder.stat().st_mtime + 37 * 3600
            ):
                self.assertFalse(manager.recent_backup())

    def test_authorize_policy_expiry_and_scope(self):
        m = Mock()
        m.ep.health.side_effect = lambda c, s, p: p.update(cluster={"name": "lab"})
        m.ep.inventory_policy.return_value = ({}, "accepted")

        def secure(p):
            if p.name == "preview.json":
                return common.canonical({"time": 10, "policy": "accepted"})
            return "{}"

        with (
            patch.object(timing, "ETC", self.d),
            patch.object(timing, "DATA", self.d),
            patch.object(timing, "secure", side_effect=secure),
            patch.object(timing, "apply") as apply,
            patch.object(timing.time, "time", return_value=911) as now,
        ):
            with self.assertRaises(common.Failure):
                timing.authorize(m, self.c, "accepted")
            apply.assert_not_called()
            now.return_value = 11
            with self.assertRaises(common.Failure):
                timing.authorize(m, self.c, "different")
            self.assertFalse((self.d / "sync.approved").exists())
            timing.authorize(m, self.c, "accepted")
            self.assertEqual((self.d / "sync.approved").read_text(), "accepted")
            apply.assert_called_once_with(m, self.c)
