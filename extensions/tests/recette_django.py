"""Recette destructive réservée à une base de laboratoire isolée avec la fixture."""

import os
import sys
from pathlib import Path

if not __debug__ or os.environ.get("LAB_DISPOSABLE") != "1":
    raise RuntimeError("Instance de recette jetable requise, assertions actives")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from common import Failure
from django.db import connection
from django_ops import run
from guests import networks
from ipam.models import VRF, IPAddress
from manager import snapshot_check
from virtualization.models import Cluster
from virtualization.models import VirtualMachine as VM

assert (
    connection.settings_dict["NAME"].startswith("lab")
    and connection.settings_dict["HOST"] == "127.0.0.1"
)
assert VM.objects.get(name="manuel").custom_field_data == {"proprietaire_local": "DSI"}
assert run("plugins", {})["version"] in ("4.7.6", "4.7.7")
assert run("diode-identity", {"managed": True}) == {}
cl = Cluster.objects.get(name="Recette")
cfg = {
    "cluster_name": "pve",
    "netbox_cluster_id": cl.pk,
    "guests": {"601": 0, "602": 0},
    "vrfs": {"192.0.2.0/24": VRF.objects.get(name="gestion").pk},
}
qemu = networks(
    {"net0": "virtio=02:00:00:00:01:01,bridge=vmbr0"},
    "qemu",
    [
        {
            "hardware-address": "02:00:00:00:01:01",
            "ip-addresses": [{"ip-address": "192.0.2.60", "prefix": 24}],
        }
    ],
)
lxc = networks({"net0": "name=eth0,hwaddr=02:00:00:00:01:02,ip=192.0.2.61/24"}, "lxc", [])
p = {
    "config": cfg,
    "guests": [
        {"kind": "qemu", "id": "601", "name": "recette-qemu", "nics": qemu},
        {"kind": "lxc", "id": "602", "name": "recette-lxc", "nics": lxc},
    ],
}
before = run("snapshot", {})
wrong = dict(cfg, guests={"601": VM.objects.get(name="manuel").pk, "602": 0})
assert run("inventory", dict(p, config=wrong))["conflicts"]
assert before == run("snapshot", {})
print("VMID lié à une VM de nom différent refusé")
plan = run("inventory", p)
assert len(plan["changes"]) == 6 and not plan["conflicts"]
assert before == run("snapshot", {})
try:
    run("inventory", dict(**p, approve="0" * 64))
except Failure:
    pass
else:
    raise AssertionError("Empreinte invalide acceptée")
assert before == run("snapshot", {})
from unittest.mock import patch

with patch.object(IPAddress, "save", side_effect=RuntimeError("incident simulé")):
    try:
        run("inventory", dict(**p, approve=plan["digest"]))
    except RuntimeError as err:
        assert str(err) == "incident simulé"
    else:
        raise AssertionError("Échec transactionnel attendu")
assert before == run("snapshot", {})
print("Simulation et annulation de la transaction vérifiées")
run("inventory", dict(**p, approve=plan["digest"]))
after = run("snapshot", {})
snapshot_check(before, after)
second = run("inventory", p)
assert not second["changes"] and not second["conflicts"]
run("inventory", dict(**p, approve=second["digest"]))
assert after == run("snapshot", {})
for host, name in [("192.0.2.60", "recette-qemu"), ("192.0.2.61", "recette-lxc")]:
    assert IPAddress.objects.get(address=host + "/24").assigned_object.virtual_machine.name == name
print("QEMU, LXC, interfaces, MAC et IP. Rejeu sans doublon")
lxc["eth0"]["addresses"] = ["192.0.2.21/24"]
assert run("inventory", p)["conflicts"]
assert after == run("snapshot", {})
print("Conflit IP et conservation des objets vérifiés")
