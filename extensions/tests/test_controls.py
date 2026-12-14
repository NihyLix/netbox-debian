import json
import os
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import common as co
import endpoints as ep
import guests
import manager as m
import render


class Controls(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.c = tomllib.loads((ROOT / "config/site.example.toml").read_text())
        self.c["netbox_host"] = "netbox.example.test"

    def test_merge_and_remove(self):
        original = "PLUGINS=['netbox_topology_views','existing']\nPLUGINS_CONFIG={'existing':{'enabled':True}}\n"
        req = "netbox-topology-views==5.0.3\nother-plugin==1.1.1\n"
        paths = [self.base / f for f in m.MANAGED]
        for p, v in zip(paths, [original, req]):
            p.write_text(v)
        with patch.object(m, "BASE", self.base):
            first = m.desired_config(self.c)
            for p, v in zip(paths, first):
                p.write_text(v)
            self.assertEqual(first, m.desired_config(self.c))
            self.assertEqual(m.desired_config(self.c, True), [original, req])
            paths[1].write_text("netbox-topology-views==4.5.0\n")
            with self.assertRaises(co.Failure):
                m.desired_config(self.c)

    def test_permissions(self):
        file = self.base / "test"
        self.assertTrue(co.atomic(file, "x"))
        self.assertFalse(co.atomic(file, "x"))
        file.chmod(0o644)
        with self.assertRaises(co.Failure):
            co.secure(file)
        link = self.base / "link"
        link.symlink_to(file)
        with self.assertRaises(co.Failure):
            co.atomic(link, "y")
        self.assertEqual(file.read_text(), "x")

    def test_static_files(self):
        root = self.base / "netbox/static"
        (root / "netbox_topology_views/img").mkdir(parents=True)
        for name in ("netbox.css", "netbox.js", "netbox_topology_views/img/router.svg"):
            (root / name).write_text("simulated")
        with patch.object(m, "user") as user:
            m.check_static(self.base)
            self.assertEqual(user.call_count, 3)
            user.assert_called_with(
                "www-data", "/usr/bin/test", "-r", root / "netbox_topology_views/img/router.svg"
            )
            (root / "netbox_topology_views/img/router.svg").unlink()
            with self.assertRaises(co.Failure):
                m.check_static(self.base)

    def test_selection(self):
        self.c["proxbox"] = False
        self.assertEqual(m.selected(self.c), ["netbox_diode_plugin"])
        self.c.update(proxbox=True, discovery_enabled=False)
        self.assertEqual(m.selected(self.c), ["netbox_proxbox"])

    def test_backend_key(self):
        key = self.base / "backend/encryption.key"
        key.parent.mkdir()
        key.write_text("test-only")
        key.chmod(0o640)
        with (
            patch.object(m, "DATA", self.base),
            patch.object(m, "secure", return_value='{"fernet":"test-only"}'),
            patch.object(m.grp, "getgrnam") as group,
            patch.object(m, "user") as user,
            patch.object(Path, "lstat") as info,
        ):
            props = list(key.stat())
            props[4] = 0
            info.return_value = os.stat_result(props)
            group.return_value.gr_gid = key.stat().st_gid
            m.backend_key_check()
            user.assert_called_once_with("proxbox-inventory", "/usr/bin/test", "-r", key)
            user.side_effect = co.Failure("lecture impossible")
            with self.assertRaises(co.Failure):
                m.backend_key_check()
            user.reset_mock(side_effect=True)
            key.write_text("changed")
            with self.assertRaises(co.Failure):
                m.backend_key_check()
            user.assert_not_called()
            info.side_effect = FileNotFoundError
            with self.assertRaises(FileNotFoundError):
                m.backend_key_check()

    def test_unknown_version(self):
        self.assertEqual(m.target_version("4.7.6"), "4.7.7")
        for tag in ("v4.7.8", "v5.0.0", "4.7.6", "latest"):
            with self.assertRaises(co.Failure):
                m.target_version("4.7.7", tag)
        (self.base / "requirements.txt").write_text("wrong")
        with self.assertRaises(co.Failure):
            m.check_version(self.base, "4.7.7")

    def test_approval(self):
        self.assertEqual(
            ep.auth_path("proxmox", 42),
            "plugins/proxbox/endpoints/proxmox/42/connection-authority/",
        )
        self.assertEqual(co.bearer("nbt_ABC.def"), {"Authorization": "Bearer nbt_ABC.def"})
        with self.assertRaises(co.Failure):
            co.bearer("nbt_ABC")
        with self.assertRaises(co.Failure):
            co.request("http://127.0.0.1/")
        with patch.object(ep, "nb", return_value={"count": 2, "next": None}):
            with self.assertRaises(co.Failure):
                ep.rows(self.c, "netbox", {})

    def test_approval_changes(self):
        (self.base / "targets.approved.json").write_text(
            json.dumps({"targets": {"proxmox": {"resolved_ipv4": "192.0.2.5"}}})
        )
        with (
            patch.object(ep, "ETC", self.base),
            patch.object(ep, "secure", side_effect=lambda p: p.read_text()),
            patch.object(ep, "address", return_value="192.0.2.6"),
            patch.object(ep, "nb") as nb,
        ):
            with self.assertRaises(co.Failure):
                ep.health(self.c, {})
            nb.assert_not_called()

    def test_discovery_fences(self):
        d = self.c["discovery"]
        self.assertEqual(render.policies(self.c)["orb"]["policies"], {})
        d.update(ip=["192.0.2.10/32"])
        with self.assertRaises(co.Failure):
            render.policies(self.c)
        d.update(allowed=["192.0.2.0/24"], snmp=["192.0.2.10"], ssh=["192.0.2.20"])
        v = render.policies(self.c)["orb"]["policies"]
        self.assertTrue(v["network_discovery"]["inventaire"]["scope"]["ping_scan"])
        self.assertEqual(
            v["snmp_discovery"]["inventaire"]["scope"]["authentication"]["security_level"],
            "authPriv",
        )
        self.assertTrue(
            v["device_discovery"]["inventaire"]["scope"][0]["optional_args"]["ssh_strict"]
        )
        d["ssh"] = ["192.0.2.0/24"]
        with self.assertRaises(co.Failure):
            render.policies(self.c)
        d.update(allowed=["10.0.0.0/8"], ip=["10.0.0.0/8"])
        with self.assertRaises(co.Failure):
            render.policies(self.c)

    def test_nic_correlation(self):
        conf = {"net0": "virtio=02:00:00:00:05:ab,bridge=vmbr0", "ipconfig0": "ip=192.0.2.1/24"}
        agent = [
            {
                "hardware-address": "02:00:00:00:05:ab",
                "ip-addresses": [
                    {"ip-address": "192.0.2.1", "prefix": 24},
                    {"ip-address": "fe80::2", "prefix": 64},
                ],
            },
            {
                "hardware-address": "02:00:00:00:05:af",
                "ip-addresses": [{"ip-address": "192.0.2.3", "prefix": 24}],
            },
        ]
        self.assertEqual(
            guests.networks(conf, "qemu", agent)["net0"]["addresses"], ["192.0.2.1/24"]
        )
        conf["net1"] = conf["net0"]
        with self.assertRaises(co.Failure):
            guests.networks(conf, "qemu", agent)
        self.assertEqual(
            guests.networks({"net0": "name=eth0,hwaddr=02:00:00:00:05:ab,ip=dhcp"}, "lxc", [])[
                "eth0"
            ]["addresses"],
            [],
        )

    def test_read_only_proxmox(self):
        with (
            patch.object(guests, "secure", return_value="test"),
            patch.object(guests, "request", return_value={"data": []}) as call,
        ):
            guests.pve_call(self.c, "/version")
            self.assertEqual(call.call_args.kwargs.get("method", "GET"), "GET")
            self.assertEqual(
                call.call_args.args, ("https://pve.example.internal:8006/api2/json/version",)
            )
        with patch.object(
            guests,
            "pve_call",
            side_effect=[{"version": "9.1"}, {"/": {"VM.Audit": 1, "VM.Allocate": 1}}],
        ):
            with self.assertRaises(co.Failure):
                guests.check_pve(self.c)

    def test_recovery(self):
        for state in ["freezing", "frozen", "restoring", "committed"]:
            with (
                patch.object(m, "GATE", self.base / "gate"),
                patch.object(
                    m, "secure", return_value=json.dumps({"state": state, "backup": "/tmp/example"})
                ),
                patch.object(m, "load_config", return_value={}),
                patch.object(m, "resume") as resume,
                patch.object(m, "restore") as restore,
                patch.object(m, "close_gate") as close,
            ):
                m.recover()
                self.assertEqual(resume.called, state == "freezing")
                self.assertEqual(restore.called, state in ("frozen", "restoring"))
                self.assertEqual(close.called, state in ("freezing", "committed"))

    def test_snapshot(self):
        before = {"dcim_cable": {"1": "a"}}
        m.snapshot_check(before, {"dcim_cable": {"1": "a", "2": "b"}})
        for after in [{}, {"dcim_cable": {}}, {"dcim_cable": {"1": "b"}}]:
            with self.assertRaises(co.Failure):
                m.snapshot_check(before, after)

    def test_invalid_archive(self):
        with self.assertRaises(co.Failure):
            m.verify_backup(Path("/tmp/archive"))
        with (
            patch.object(m, "BACKUPS", self.base),
            patch.object(m, "secure", side_effect=lambda p: p.read_text()),
        ):
            folder = self.base / "20260101T000000Z-12345678"
            folder.mkdir()
            (folder / "checksums.json").write_text("{}")
            with self.assertRaises(co.Failure):
                m.verify_backup(folder)

    def test_pending_requires_operator(self):
        from contextlib import nullcontext

        state = {
            k: {"target": {"name": k}, "target_fingerprint": "e" * 64}
            for k in ("fastapi", "netbox", "proxmox")
        }
        with (
            patch.object(ep, "ETC", self.base),
            patch.object(ep, "admin", return_value=nullcontext({})),
            patch.object(ep, "configure", return_value=state),
            patch.object(ep, "address", return_value="192.0.2.2"),
            patch.object(ep, "backend") as backend,
            patch.object(ep, "nb") as rest,
        ):
            self.assertFalse(ep.provision(self.c, {"service_token": "SECRET_TEST"}))
            backend.assert_not_called()
            rest.assert_not_called()
            self.assertFalse((self.base / "targets.approved.json").exists())
            review = (self.base / "targets.review.json").read_text()
            self.assertNotIn("SECRET_TEST", review)
            self.assertEqual(len(json.loads(review)["targets"]), 3)

    def test_identical_install_avoids_restart(self):
        (self.base / "installed.json").write_text("{}")
        for marker in ("targets.approved.json", "fast.approved", "pve-token.sha256"):
            (self.base / marker).touch()
        with (
            patch.object(m, "user"),
            patch.object(m, "digest", return_value="{}"),
            patch.object(m, "ETC", self.base),
            patch.object(m, "check", return_value=("4.7.6", set())),
            patch.object(m, "same_install"),
            patch.object(m, "secure", return_value="{}"),
            patch.object(m, "installed_services", return_value=["unit"]),
            patch.object(m, "active", return_value=True),
            patch.object(m, "local_health"),
            patch.object(ep, "health") as health,
            patch.object(m, "cold_backup") as backup,
            patch.object(m, "ctl") as ctl,
            patch.object(ep, "provision") as provision,
        ):
            self.assertEqual(m.install(self.c), 0)
            if self.c["proxbox"]:
                health.side_effect = co.Failure("HTTP 503")
                with self.assertRaises(co.Failure):
                    m.install(self.c)
            backup.assert_not_called()
            ctl.assert_not_called()
            provision.assert_not_called()
            health.side_effect = [ep.MissingRegistration("absent"), None]
            provision.return_value = True
            self.assertEqual(m.install(self.c), 0)
            provision.assert_called_once_with(self.c, {})

    def test_incompatible_before_freeze(self):
        with (
            patch.object(m, "check", return_value=("4.7.6", set())),
            patch.object(m, "cold_backup") as backup,
            patch.object(m, "ctl") as ctl,
        ):
            with self.assertRaises(co.Failure):
                m.install(self.c, "4.8.0")
            backup.assert_not_called()
            ctl.assert_not_called()


if __name__ == "__main__":
    unittest.main()
