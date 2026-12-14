"""Contrats API réels dans un laboratoire jetable. Aucune connexion au cluster."""

import os
import secrets
import sys
from pathlib import Path

if not __debug__ or os.environ.get("LAB_DISPOSABLE") != "1":
    raise RuntimeError("Base de laboratoire requise, assertions actives")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from django.contrib.auth import get_user_model
from django.db import connection
from django_ops import run
from rest_framework.test import APIClient
from users.models import Token

if not (
    connection.settings_dict["NAME"].startswith("lab")
    and connection.settings_dict["HOST"] == "127.0.0.1"
):
    raise RuntimeError("Base de laboratoire requise")
secret = secrets.token_hex(20)
a = run("account", {"token": secret})
assert a == run("account", {"token": secret})
assert Token.objects.get(key=a["key"]).write_enabled is False
policy = {"ips": ["127.0.0.1", "192.0.2.2"]}
run("settings", policy)
assert run("settings", policy) == {"changed": 0}
operator = get_user_model().objects.create_superuser(username="lab-operator", password=None)
auth = run("issue", {"operator": operator.username})
try:
    api = APIClient()
    api.credentials(HTTP_AUTHORIZATION=auth["auth"])
    for kind, payload in [
        (
            "netbox",
            dict(
                domain="netbox.example.test",
                name="inventory-netbox",
                port=443,
                verify_ssl=True,
                token_version="v2",
                token_key=a["key"],
                token_secret=secret,
            ),
        ),
        (
            "proxmox",
            dict(
                domain="pve.example.test",
                name="inventory-proxmox",
                port=8006,
                verify_ssl=True,
                username="netbox-inventory@pve",
                token_name="inventory",
                token_value=secrets.token_hex(16),
                mode="cluster",
                enabled=True,
                allow_writes=False,
            ),
        ),
    ]:
        path = f"/api/plugins/proxbox/endpoints/{kind}/"
        reply = api.post(path, payload, format="json", secure=True, REMOTE_ADDR="127.0.0.1")
        assert reply.status_code == 201, reply.status_code
        path += str(reply.data["id"]) + "/connection-authority/"
        state = api.get(path, secure=True, REMOTE_ADDR="127.0.0.1")
        assert state.status_code == 200 and not state.data["approved"]
        for fp, expected in [("0" * 64, 409), (state.data["target_fingerprint"], 200)]:
            reply = api.put(
                path,
                {"target_fingerprint": fp},
                format="json",
                secure=True,
                REMOTE_ADDR="127.0.0.1",
            )
            assert reply.status_code == expected, reply.status_code
        assert reply.data["approved"]
        print(kind, "POST 201, GET 200, PUT obsolète 409, PUT valide 200")
finally:
    run("revoke", {"operator": operator.username, "id": auth["id"]})
assert not Token.objects.filter(pk=auth["id"]).exists()
print("Jeton temporaire révoqué")
