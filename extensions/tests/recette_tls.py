"""Serveur PVE factice sur localhost:8006, vrai TLS, SDK installé dans le venv de recette."""

import hashlib
import json
import os
import ssl
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import backend
import common
import manager
import pve_tls


class Handler(BaseHTTPRequestHandler):
    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"data":{"version":"9.0"}}')

    def log_message(self, *a):
        pass


def test():
    def openssl(*cmd):
        subprocess.run(["openssl", *cmd], check=True, capture_output=True)

    openssl(
        "req",
        "-new",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-days",
        "2",
        "-keyout",
        "root.key",
        "-out",
        "ca.pem",
        "-subj",
        "/CN=Test",
        "-addext",
        "basicConstraints=critical,CA:TRUE",
    )
    openssl(
        "req",
        "-new",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        "leaf.key",
        "-out",
        "leaf.csr",
        "-subj",
        "/CN=localhost",
    )
    Path("san").write_text(
        "subjectAltName=DNS:localhost\nbasicConstraints=critical,CA:FALSE\nextendedKeyUsage=serverAuth\n"
    )
    openssl(
        "x509",
        "-req",
        "-in",
        "leaf.csr",
        "-CA",
        "ca.pem",
        "-CAkey",
        "root.key",
        "-set_serial",
        "123",
        "-days",
        "2",
        "-extfile",
        "san",
        "-out",
        "leaf.pem",
    )
    ca = Path("ca.pem").resolve()
    c = {
        "pve_host": "localhost",
        "trust_file": str(ca),
        "pve_ca_file": str(ca),
        "pve_ca_sha256": hashlib.sha256(ssl.PEM_cert_to_DER_cert(ca.read_text())).hexdigest(),
    }
    server = HTTPServer(("127.0.0.1", 8006), Handler)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain("leaf.pem", "leaf.key")
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        try:
            manager.tls_test("localhost", 8006, ca, 0, pve=c)
        except common.Failure as err:
            assert "code 92" in str(err), err
        else:
            raise AssertionError("CA non conforme acceptée en strict")
        c["pve_tls"] = "legacy-ca"
        original = Path.lstat

        def local_stat(p):
            info = list(original(p))
            if p == ca:
                info[4] = 0
            return os.stat_result(info)

        with patch.object(Path, "lstat", local_stat):
            manager.tls_test("localhost", 8006, ca, 0, pve=c)
            assert (
                common.request("https://localhost:8006/api2/json/version", pve=c)["data"]["version"]
                == "9.0"
            )
            rule = pve_tls.policy(c)
            for url, settings in [
                ("localhost:8006", dict(c, pve_ca_sha256="0" * 64)),
                ("127.0.0.1:8006", dict(c, pve_host="127.0.0.1")),
                ("localhost:9000", c),
            ]:
                try:
                    common.request("https://" + url + "/api2/json/version", pve=settings)
                except common.Failure:
                    pass
                else:
                    raise AssertionError(url)
        path = Path("approval.json")
        path.write_text(json.dumps(dict(rule, ipv4="127.0.0.1")))
        cls = backend.verify()
        backend.adapt(cls, path)
        backend.adapt(cls, path)
        args = dict(
            host="localhost",
            service_config=SimpleNamespace(api_path_prefix="/api2/json"),
            auth=None,
        )
        sdk = cls(port=8006, **args)
        assert pve_tls.negotiate("localhost", 8006, sdk._ssl)
        assert cls(port=8007, **args)._ssl.verify_flags & ssl.VERIFY_X509_STRICT
        assert sdk._ssl.check_hostname and sdk._ssl.verify_mode == ssl.CERT_REQUIRED
        print("TLS 92, requête HTTPS, SDK, refus CA, nom et port vérifiés")
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions requises")
    with tempfile.TemporaryDirectory() as d:
        os.chdir(d)
        test()
