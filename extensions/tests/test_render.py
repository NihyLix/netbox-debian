"""Contrats locaux de génération. Le dépôt Diode amont n'est jamais exécuté."""

import hashlib
import http.client
import json
import os
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import types
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import render


@unittest.skipUnless(
    os.environ.get("DIODE_DOCKER"), "DIODE_DOCKER vers les modèles épinglés requis"
)
class RealTemplates(unittest.TestCase):
    def test_templates(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            c = tomllib.loads((ROOT / "config/site.example.toml").read_text())
            c.update(netbox_host="netbox.example.test")
            c["discovery"].update(allowed=["192.0.2.0/29"], ip=["192.0.2.3/32"])
            stack = p / "data/stack"
            for d in ["data/backend", "etc", "base", "data/stack/sources"]:
                (p / d).mkdir(parents=True)
            spec = json.loads((ROOT / "locks/diode.json").read_text())
            for name, expected in spec["files"].items():
                f = Path(os.environ["DIODE_DOCKER"]) / name
                self.assertEqual(hashlib.sha256(f.read_bytes()).hexdigest(), expected)
                shutil.copyfile(f, stack / "sources" / f.name)
            with (
                patch.multiple(
                    render,
                    STACK=stack,
                    TLS=p / "etc/tls",
                    ETC=p / "etc",
                    DATA=p / "data",
                    BASE=p / "base",
                ),
                patch.object(
                    render.grp, "getgrnam", return_value=types.SimpleNamespace(gr_gid=os.getgid())
                ),
                patch.object(render, "secure", side_effect=lambda f: Path(f).read_text()),
                patch.object(os, "fchown"),
            ):
                s = render.material(c)
                render.render(c, s)
                conf = stack / "compose.json"
                first = conf.stat().st_mtime_ns
                render.render(c, render.material(c))
                self.assertEqual(first, conf.stat().st_mtime_ns)
                self.assertEqual(stat.S_IMODE(conf.stat().st_mode), 0o600)
                doc = json.loads(conf.read_text())["services"]
                self.assertIn("AUTO_APPLY_CHANGESETS=false", doc["diode-reconciler"]["environment"])
                self.assertEqual(doc["orb"]["profiles"], ["discovery"])
                for v in doc.values():
                    self.assertRegex(v["image"], r"@sha256:[a-f0-9]{64}$")
                    self.assertNotIn(":latest", v["image"])
                gateway = (stack / "gateway.conf").read_text()
                self.assertNotIn("bulk-plan-apply", gateway)
                self.assertIn("allow 172.30.96.3/32;", gateway)
                self.assertIn("proxy_set_header Host netbox.example.test;", gateway)
                self.assertNotIn("listen 0.0.0.0", gateway)
                subprocess.run(
                    [
                        "openssl",
                        "verify",
                        "-verify_ip",
                        "172.30.96.1",
                        "-CAfile",
                        stack / "ca.pem",
                        stack / "gateway/tls.crt",
                    ],
                    check=True,
                    capture_output=True,
                )
                if os.environ.get("COMPOSE_BIN"):
                    args = [os.environ["COMPOSE_BIN"], "-f", str(conf)]
                    subprocess.run(
                        [*args, "--profile", "discovery", "config", "--quiet"],
                        cwd=stack,
                        check=True,
                    )
                    services = subprocess.check_output(
                        [*args, "config", "--services"], cwd=stack, text=True
                    ).splitlines()
                    self.assertNotIn("orb", services)
                    self.assertEqual(len(services), 9)
                    compiled = json.loads(
                        subprocess.check_output(
                            [*args, "--profile", "discovery", "config", "--format", "json"],
                            cwd=stack,
                        )
                    )
                    self.assertEqual(compiled["services"]["orb"]["restart"], "no")
                    self.assertEqual(compiled["services"]["orb"]["image"], doc["orb"]["image"])
                    self.assertEqual(
                        compiled["services"]["diode-reconciler"]["environment"][
                            "NETBOX_DIODE_PLUGIN_SKIP_TLS_VERIFY"
                        ],
                        "false",
                    )
                if os.environ.get("NGINX_BIN"):
                    file = stack / "test.conf"
                    test = gateway.replace("listen 172.30.96.1:", "listen 127.0.0.1:").replace(
                        "/run/netbox-integrations-gateway/pid", str(p / "nginx.pid")
                    )
                    paths = " ".join(
                        k + "_temp_path " + str(p / k) + ";"
                        for k in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi")
                    )
                    file.write_text(test.replace("http {", "http { " + paths))
                    subprocess.run(
                        [os.environ["NGINX_BIN"], "-p", td, "-e", "stderr", "-t", "-c", file],
                        check=True,
                    )

                    if os.environ.get("NGINX_LIVE") == "1":
                        self.run_gateway(p, file, stack)

    def run_gateway(self, p, file, stack):
        class FakeNetBox(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                ok = (
                    self.headers.get("Host") == "netbox.example.test"
                    and self.headers.get("X-Forwarded-Proto") == "https"
                    and self.headers.get("Authorization") == "Bearer local-test"
                )
                self.send_response(200 if ok else 400)
                self.end_headers()
                self.wfile.write(b"{}")

        app = HTTPServer(("127.0.0.1", 0), FakeNetBox)
        threading.Thread(target=app.serve_forever, daemon=True).start()
        self.addCleanup(app.server_close)
        self.addCleanup(app.shutdown)
        file.write_text(
            file.read_text().replace("127.0.0.1:8001", "127.0.0.1:" + str(app.server_port))
        )
        ctx = ssl.create_default_context(cafile=str(stack / "ca.pem"))

        def call(port, path, host):
            conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=3, context=ctx)
            try:
                conn.request(
                    "GET", path, headers={"Host": host, "Authorization": "Bearer local-test"}
                )
                return conn.getresponse().status
            finally:
                conn.close()

        proc = subprocess.Popen(
            [
                os.environ["NGINX_BIN"],
                "-p",
                str(p),
                "-c",
                str(file),
                "-e",
                "stderr",
                "-g",
                "daemon off;",
            ],
            stderr=subprocess.DEVNULL,
        )
        try:
            for i in range(50):
                try:
                    self.assertEqual(call(19443, "/api/status/", "localhost"), 200)
                    break
                except ConnectionRefusedError:
                    time.sleep(0.1)
            else:
                self.fail("Nginx ne répond pas")
            self.assertEqual(call(19443, "/login/", "localhost"), 403)
            self.assertEqual(call(19444, "/api/plugins/diode/default-branch/", "172.30.96.1"), 403)
            self.assertEqual(call(19444, "/api/plugins/diode/bulk-plan-apply/", "172.30.96.1"), 403)
            with self.assertRaises(http.client.RemoteDisconnected):
                call(19443, "/api/status/", "invalid.example.test")
        finally:
            proc.terminate()
            proc.wait(timeout=10)
