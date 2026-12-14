"""Base jetable migrée après recette_sync.py. Entrées synthétiques, modèles et signaux réels."""

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

if not __debug__ or os.environ.get("LAB_DISPOSABLE") != "1":
    raise RuntimeError("Base de laboratoire requise")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from django_ops import run  # isort: skip

from common import Failure, canonical
from dcim.models import (
    Cable,
    Device,
    DeviceRole,
    DeviceType,
    Interface,
    Manufacturer,
    Site,
)
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from guests import networks
from ipam.models import VLAN, VRF, IPAddress, Prefix, VLANGroup
from netbox_topology_views.models import Coordinate, CoordinateGroup
from netbox_topology_views.views import get_topology_data
from probes import drives, facts
from virtualization.models import Cluster, VirtualDisk
from virtualization.models import VirtualMachine as VM

assert connection.settings_dict["HOST"] == "127.0.0.1" and connection.settings_dict[
    "NAME"
].startswith("lab21")
assert run("plugins", {})["version"] == "4.7.7"
cl = Cluster.objects.get(name="Recette")
sites = [Site.objects.create(name="Zone " + s, slug="zone-" + s).pk for s in ("a", "b")]
groups = [
    VLANGroup.objects.create(
        name="g" + str(i),
        slug="g" + str(i),
        scope_type=ContentType.objects.get_for_model(Site),
        scope_id=i,
    ).pk
    for i in sites
]
model = DeviceType.objects.create(
    manufacturer=Manufacturer.objects.create(name="Lab", slug="lab-21"),
    model="Dummy",
    slug="type-21",
)
role = DeviceRole.objects.create(name="Lab", slug="role-21")
config = dict(
    cluster_name="test", netbox_cluster_id=cl.pk, guests={}, nodes={}, vrfs={}, mode="all"
)
options = dict(
    disk_classes=["data", "rootfs", "mount"],
    storage=[],
    exclude_interfaces=[],
    exclude_networks=[],
    routing=[],
    device=[],
    vlan=[],
    context=[],
    subnet=[],
    priority=[dict(prefix="192.0.2.90/32", vrf="a", interface="net0")],
)
sources = dict(devices=[], neighbors=[], errors=[])
for i, s in enumerate(("a", "b")):
    options["routing"].append(dict(key=s, name="vrf-" + s, rd=f"64512:{i + 101}"))
    options["vlan"].append(dict(vid=17, name="réseau-" + s, site=sites[i], group=groups[i]))
    options["context"].append(dict(bridge="br-" + s, vid=17, site=sites[i], group=groups[i], vrf=s))
    options["subnet"].append(dict(prefix="192.0.2.0/24", vrf=s, status="container"))
    options["device"].append(
        dict(
            key=s,
            serial="fixture-" + s,
            name="switch-" + s,
            site=sites[i],
            model=model.pk,
            role=role.pk,
            ports={"eth1": "1000base-t", "eth2": "1000base-t", "ae0": "lag", "v1": "virtual"},
        )
    )
    sources["devices"].append(
        dict(
            key=s,
            source="simulation",
            model="Dummy",
            ports={"eth1": {"mtu": 1500}, "ae0": {}, "eth2": {"lag": "ae0"}, "v1": {}},
            vlans={},
        )
    )
    sources["neighbors"].append(dict(a=[s, "eth1"], b=["ba"[i], "eth1"], protocol="lldp"))


def guest(gid, kind, conf, agent):
    nics = networks(conf, kind, [])
    facts(nics, conf, kind, agent, [])
    return dict(
        id=gid,
        identity="fixture-" + gid,
        kind=kind,
        node="one",
        name="test-" + gid,
        nics=nics,
        warnings=[],
        resources=dict(memory=2048, vcpus=2),
        drives=drives(conf, kind),
    )


q = guest(
    "821",
    "qemu",
    dict(
        net0="virtio=02:00:00:21:00:01,tag=17,bridge=br-a",
        net1="virtio=02:00:00:21:00:02,tag=17,bridge=br-b",
        ipconfig1="ip=192.0.2.90/25",
        scsi0="pool:disk-821,size=10G,serial=one",
        sata2="store:disk-2,size=512M",
        efidisk0="boot:efi,size=4M",
    ),
    [
        {
            "hardware-address": "02:00:00:21:00:01",
            "ip-addresses": [{"ip-address": a, "prefix": 25} for a in ["192.0.2.91", "192.0.2.90"]],
        }
    ],
)
lxc = guest(
    "822",
    "lxc",
    dict(
        net0="name=eth0,hwaddr=02:00:00:21:00:03,bridge=br-a,tag=17,ip=192.0.2.92/25",
        rootfs="store:ct,size=8G",
        mp0="pool:extra,mp=/data,size=4G",
    ),
    [],
)
p = dict(
    config=config,
    options=options,
    categories=["vm", "disks", "ip", "primary", "vrfs", "prefixes", "vlans", "devices", "topology"],
    policy="test",
    guests=[q, lxc],
    observations=sources,
    states={},
    now=1,
)


def run21(**changes):
    return json.loads(canonical(run("inventory21", dict(p, **changes))))


def cycle(**kw):
    r = run21(automatic=True, **kw)
    assert not r["conflicts"], (r["conflicts"], r["failed_jobs"])
    p.update(states=r["states"], previous=r["links"], now=p["now"] + 1)
    return r


before = run("snapshot", {})
first = run21()
assert not first["conflicts"], first
assert before == run("snapshot", {})
assert not run21(categories=["topology"])["changes"]
assert all(
    x.get("create") in ("virtualmachine", "vminterface")
    for x in run21(categories=["vm"])["changes"]
)
try:
    run21(approve=first["digest"], policy="modifiée")
except Failure:
    pass
else:
    raise AssertionError("plan périmé accepté")
with patch.object(VirtualDisk, "save", side_effect=RuntimeError("coupure simulée")):
    try:
        run21(approve=first["digest"])
    except RuntimeError:
        pass
    else:
        raise AssertionError("Interruption attendue")
assert before == run("snapshot", {}) and not VM.objects.filter(name="test-821").exists()
print("Lecture seule, périmètres, plan périmé et rollback transactionnel OK", flush=True)
first = run21(approve=first["digest"])
p.update(states=first["states"], previous=first["links"], now=2)
assert not first["conflicts"]
assert VRF.objects.filter(name__in=["vrf-a", "vrf-b"]).count() == 2
assert Prefix.objects.filter(prefix="192.0.2.0/25", vrf__name__in=["vrf-a", "vrf-b"]).count() == 2
assert VLAN.objects.filter(group_id__in=groups, vid=17).count() == 2
vm = VM.objects.get(name="test-821")
assert str(vm.primary_ip4.address) == "192.0.2.90/25"
assert IPAddress.objects.filter(address="192.0.2.90/25").count() == 2
assert VM.objects.get(name="test-822").virtualdisks.count() == 2
assert vm.disk == sum(d.size for d in vm.virtualdisks.all()) and vm.virtualdisks.count() == 2
assert (
    Interface.objects.filter(name="eth2", lag__name="ae0", device__site_id__in=sites).count() == 2
)
print("QEMU, LXC, IP, priorités, VRF chevauchantes, préfixes, VLAN, disques et LAG OK", flush=True)
second = cycle()
assert not second["changes"] and not second["missing"], second
assert vm.interfaces.get(name="net0").untagged_vlan.group_id == groups[0]
assert vm.interfaces.get(name="net0").vrf.name == "vrf-a"
print("Deuxième passage sans écritures", flush=True)
old = vm.virtualdisks.get(description__startswith="scsi0").pk
q["node"] = "two"
q["drives"]["virtio1"] = q["drives"].pop("scsi0") | dict(
    bytes=20 * 1024**3, volume="store:disk-new", bus="virtio"
)
grow = cycle()
vm.refresh_from_db()
assert (
    vm.virtualdisks.count() == 2
    and vm.virtualdisks.get(pk=old).size
    == (20 * 1024**3 + grow["disk_base"] ** 2 - 1) // grow["disk_base"] ** 2
)
assert not cycle()["changes"]
print("Extension, changement de contrôleur, déplacement, migration et rejeu OK", flush=True)
old_drives = q["drives"].copy()
q["drives"].pop("sata2")
assert cycle()["missing"] and vm.virtualdisks.count() == 2
q["drives"] = old_drives
info = q["nics"]["net0"]
info["addresses"].remove("192.0.2.91/25")
assert cycle()["missing"] and IPAddress.objects.filter(address="192.0.2.91/25").exists()
info["addresses"].append("192.0.2.92/25")
info["evidence"]["192.0.2.92/25"] = ["qga"]
assert run21()["conflicts"]
info["addresses"].pop()
disk = VirtualDisk.objects.get(pk=old)
disk.description = "Saisie locale"
disk.save()
assert run21()["conflicts"]
assert VirtualDisk.objects.get(pk=old).description == "Saisie locale"
print("Disparitions, collision et propriété manuelle OK", flush=True)
p["categories"] = ["devices", "topology", "cables"]
qset = Device.objects.filter(site_id__in=sites)
group = CoordinateGroup.objects.create(name="test-21")
coord = Coordinate.objects.create(group=group, device=qset.first(), x=121, y=84)
count = Cable.objects.count()
cables = cycle()
assert Cable.objects.count() == count + 1, cables
assert not cycle()["changes"]
coord.refresh_from_db()
assert (coord.x, coord.y) == (121, 84)
viewer = get_user_model().objects.filter(is_superuser=True).first()
assert viewer
view = get_topology_data(
    qset,
    viewer,
    True,
    [],
    True,
    False,
    False,
    False,
    False,
    False,
    False,
    False,
    False,
    False,
    False,
    group.pk,
    False,
    False,
    False,
    1,
    [],
)
assert len(view["edges"]) == 1 and len(view["nodes"]) == 2
sources["neighbors"] = [
    dict(a=[x, "eth1"], b=[y, "eth2"], protocol="lldp") for x, y in (("a", "b"),)
] + [dict(a=["b", "eth2"], b=["a", "eth1"], protocol="lldp")]
assert run21()["conflicts"] and Cable.objects.count() == count + 1
sources["neighbors"] = [
    dict(a=[x, "ae0"], b=[y, "ae0"], protocol="lldp") for x, y in (("a", "b"), ("b", "a"))
]
assert not run21()["changes"]
assert VM.objects.get(name="manuel").custom_field_data == {"proprietaire_local": "DSI"}
print("Câble natif, Topology Views, positions, port occupé, LAG et champs manuels OK")


# Même chaîne de sélection, collecte, plan et preuve que la commande du minuteur.
# On isole le transport PVE, le système d'exploitation et le changement d'UID.
def exercise_workflow():
    import contextlib
    import io
    import tempfile
    from types import SimpleNamespace
    from unittest.mock import Mock

    import catalog
    import endpoints
    import guests
    import scope
    import timing
    import workflow

    rows = [
        dict(
            name="batch-824",
            vmid=824,
            status="running",
            uid="fixture",
            type="lxc",
            node="one",
            maxcpu=2,
            maxmem=2**31,
        )
    ]

    def probe(c, secrets, store):
        store.update(rows=rows, cluster=dict(nodes=["one"], name="test"))

    def get(c, path):
        return {
            "/nodes/one/lxc/824/config?current=1": dict(
                hostname="batch-824",
                rootfs="store:ct824,size=4G",
                net0="name=eth0,hwaddr=02:00:00:21:00:24,bridge=br-a,ip=dhcp",
            ),
            "/nodes/one/lxc/824/interfaces": [
                {"name": "eth0", "hwaddr": "02:00:00:21:00:24", "inet": "203.0.113.24/26"}
            ],
            "/cluster/resources?type=vm": rows,
        }[path]

    def worker(cmd, payload):
        return json.loads(canonical(run(cmd, json.loads(canonical(payload)))))

    with tempfile.TemporaryDirectory() as name, contextlib.ExitStack() as stack:
        path = Path(name)
        (path / "targets.approved.json").write_text("{}")
        file = path / "inventory.toml"
        file.write_text('enabled=["vm","ip","disks"]')

        def read(p):
            return Path(p).read_text().strip()

        cfg = scope.configure(
            dict(
                proxbox=True,
                discovery_enabled=False,
                netbox_cluster_id=cl.pk,
                sync=dict(enabled=True),
                vrfs={"203.0.113.0/26": 0},
            )
        )
        for label in ("AUTH", "PAUSE", "CLOCK", "REVIEW", "STATUS", "REPORT"):
            stack.enter_context(patch.object(workflow, label, path / label))
        stack.enter_context(patch.multiple(workflow, ETC=path, DATA=path, secure=read))
        stack.enter_context(patch.object(catalog, "secure", side_effect=read))
        opts = catalog.read(file)
        stack.enter_context(patch.object(catalog, "read", return_value=opts))
        stack.enter_context(
            patch.multiple(
                endpoints,
                health=probe,
                worker=worker,
                pve_call=get,
                ETC=path,
                DATA=path,
                secure=read,
            )
        )
        stack.enter_context(patch.object(guests, "pve_call", side_effect=get))
        stack.enter_context(patch.object(timing, "apply"))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        m = Mock(GATE=path / "gate")
        m.recent_backup.return_value = True

        def preview():
            assert (
                workflow.run(m, cfg, SimpleNamespace(action="preview", only=None, format="json"))
                == 0
            )
            return workflow.read(workflow.REVIEW)

        plan = preview()
        assert workflow.run(m, cfg, SimpleNamespace(action="apply", hash=plan["digest"])) == 0
        vm = VM.objects.get(name="batch-824")
        assert vm.virtualdisks.count() == 1 and vm.interfaces.get().ip_addresses.count() == 1
        plan = preview()
        workflow.run(m, cfg, SimpleNamespace(action="authorize", hash=plan["policy"]))
        assert workflow.run(m, cfg, None, True) == 0
        assert workflow.read(workflow.STATUS)["state"] == "unchanged"
        assert not workflow.read(workflow.REPORT)["changes"]
        assert workflow.run(m, cfg, None, True) is None


exercise_workflow()
print("Collecte et orchestration simulées, ORM réelle, double empreinte et cycle automatique OK")
