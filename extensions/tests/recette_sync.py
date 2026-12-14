"""Sur la fixture après recette_django. PVE simulé, ORM NetBox et PostgreSQL réels."""

import os
import sys
from pathlib import Path
from unittest.mock import patch

if not __debug__ or os.environ.get("LAB_DISPOSABLE") != "1":
    raise RuntimeError("Base de laboratoire requise")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from django.db import connection
from django_ops import run
from guests import collect
from ipam.models import VRF
from scope import configure
from virtualization.models import Cluster
from virtualization.models import VirtualMachine as VM

assert (
    connection.settings_dict["NAME"].startswith("lab")
    and connection.settings_dict["HOST"] == "127.0.0.1"
)
cl = Cluster.objects.get(name="Recette")
cfg = configure(
    dict(
        proxbox=True,
        cluster_name="test",
        netbox_cluster_id=cl.pk,
        sync=dict(enabled=True),
        vrfs={"192.0.2.0/24": VRF.objects.get(name="gestion").pk},
        mode="all",
    )
)
cluster = {"name": "test", "nodes": ["node-a", "node-b", "node-c"]}


def row(i, name, kind="qemu"):
    return {
        "name": name,
        "vmid": i,
        "uid": "fixture-" + str(i),
        "node": "node-a",
        "type": kind,
        "status": "running",
        "maxmem": 2147483648,
        "maxcpu": 2,
    }


rows = [row(710, "guest-test"), row(711, "ct-test", "lxc"), row(712, "manuel")]


def config(c, path):
    entry = next(g for g in rows if str(g["vmid"]) in path)
    i = entry["vmid"]
    return {
        "name": entry["name"],
        "hostname": entry["name"],
        "net0": ("name=eth0,hwaddr=" if i == 711 else "virtio=")
        + f"02:00:00:00:12:{i - 700:02},bridge=vmbr0,tag=17",
    }


def sync(previous=None):
    with patch("guests.pve_call", side_effect=config):
        items, failed = collect(cfg, cluster, rows)
    assert not failed
    return run(
        "inventory", {"automatic": True, "previous": previous or {}, "guests": items, "config": cfg}
    )


first = sync()
assert len(first["conflicts"]) == 1 and first["inventoried"] == ["710", "711"]
assert not sync(first["links"])["changes"]
assert len(sync({"710": 999999})["conflicts"]) == 2
vm = VM.objects.get(name="guest-test")
vm.memory = 3072
vm.description = "Manuelle"
vm.save()
rows[0].update(name="nouveau-nom", node="node-b", maxcpu=4, maxmem=4294967296, status="stopped")
rows.append(row(713, "ajout-dynamique"))
second = sync()
vm.refresh_from_db()
assert vm.name == "nouveau-nom" and vm.vcpus == 4 and vm.status == "offline", second
assert vm.memory == 3072 and vm.description == "Manuelle"
assert VM.objects.filter(name="ajout-dynamique").count() == 1
assert not sync()["changes"]
rows[0].update(uid="autre-generation", name="vmid-reutilise")
third = sync()
assert len(third["conflicts"]) == 2 and not VM.objects.filter(name="vmid-reutilise").exists()
assert VM.objects.filter(name="nouveau-nom").count() == 1
assert VM.objects.get(name="manuel").custom_field_data == {"proprietaire_local": "DSI"}
print(
    "Auto QEMU/LXC, conflit isolé, ajout, rejeu, renommage, migration, état, CPU, champ manuel et réutilisation OK"
)
