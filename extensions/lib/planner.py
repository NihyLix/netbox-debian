"""Moteur 2.1. Construire un plan sans écriture, le recalculer sous verrou avant commit."""

from collections import Counter
from copy import deepcopy

from common import Failure, digest, require
from dcim.models import (
    Cable,
    CableTermination,
    Device,
    DeviceRole,
    DeviceType,
    Interface,
    MACAddress,
    Site,
)
from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import IntegrityError, connection, transaction
from inventory import reconcile_one
from ipam.models import VLAN, VRF, IPAddress, Prefix, Role, VLANGroup
from ownership import STATE
from virtualization.models import Cluster, VirtualDisk
from virtualization.models import VirtualMachine as VM
from virtualization.models import VMInterface as NIC

ERRORS = (
    Failure,
    ValidationError,
    ObjectDoesNotExist,
    ValueError,
    TypeError,
    IntegrityError,
    KeyError,
)
MODELS = [
    Device,
    Interface,
    Cable,
    CableTermination,
    Site,
    DeviceType,
    DeviceRole,
    MACAddress,
    IPAddress,
    Prefix,
    VLAN,
    VRF,
    VLANGroup,
    Role,
    VM,
    NIC,
    VirtualDisk,
    Cluster,
    Interface.tagged_vlans.through,
    NIC.tagged_vlans.through,
]


def one(query):
    rows = list(query[:2])
    require(len(rows) <= 1, "plusieurs correspondances NetBox")
    return rows[0] if rows else None


def scalar(v):
    return v if type(v) in (str, int, bool, type(None), float) else str(v)


def key(*parts):
    return "/".join(str(s).replace("%", "%25").replace("/", "%2F") for s in parts)


def value(ref):
    return ref.pk if hasattr(ref, "pk") else ref


def proof(obj):
    return [obj._meta.label, obj.pk, str(getattr(obj, "created", None))]


class Plan:
    def __init__(self, p):
        self.payload = p
        self.options = p["options"]
        self.only = set(p["categories"])
        self.states = deepcopy(p.get("states", {}))
        self.old = p.get("states", {})
        self.seen = {}
        self.jobs = []
        self.ids = {}
        self.planned = set()
        self.changes = []
        self.conflicts = list(p.get("failures", []))
        self.ignored = []
        self.existing = {}
        self.links = {}
        self.nics = {}
        self.vms = {}
        self.owned_nics = set()
        self.guests = {}
        self.ports = {}
        self.owned_ports = set()
        self.missing = list(p.get("missing", []))
        self.sources = p.get("observations", {})
        self.conflicts.extend(self.sources.get("errors", []))

    def guard(self, label, exc):
        self.conflicts.append(
            label
            + ": "
            + (str(exc) if isinstance(exc, Failure) else "validation refusée " + type(exc).__name__)
        )

    def skip(self, k, reason, **details):
        self.ignored.append(dict(key=k, reason=reason, **details))

    def match(self, k, obj):
        self.existing[k] = [obj.pk, str(getattr(obj, "last_updated", None))]
        return obj

    def observe(self, k, category, source, facts, confidence="confirmé"):
        self.seen[k] = dict(category=category, source=source, facts=facts, confidence=confidence)

    def owned(self, k, obj):
        return obj is not None and self.old.get(k, {}).get("identity") == proof(obj)

    def resolve(self, x):
        if isinstance(x, dict) and set(x) == {"ref"}:
            return self.ids[x["ref"]]
        return x

    def write(self, k, model, fields, obj=None, meta=None):
        """Les références de création ne dépendent pas de la prochaine séquence SQL."""
        require(k not in self.planned, "opération en double")
        self.planned.add(k)
        if obj:
            self.match(k, obj)
            before = {f: scalar(getattr(obj, f)) for f in fields}
            fields = {f: v for f, v in fields.items() if before[f] != v}
            if not fields:
                return obj.pk
            item = dict(update=model._meta.label, id=obj.pk, before={f: before[f] for f in fields})
        else:
            require(
                k not in self.old or not self.old[k].get("identity"), "objet géré perdu ou déplacé"
            )
            item = dict(create=model._meta.label)
        item.update(key=k, values=fields)
        self.changes.append(item)

        def save():
            row = obj if obj else model()
            if obj:
                row.snapshot()
            for f, v in fields.items():
                setattr(row, f, self.resolve(v))
            row.full_clean()
            row.save()
            self.ids[k] = row.pk
            previous = self.states.get(k, {})
            previous.update(
                identity=proof(row),
                owner="inventory",
                last=previous.get("last", {}) | {f: self.resolve(v) for f, v in fields.items()},
                **(meta or {}),
            )
            self.states[k] = previous

        self.jobs.append((k, save))
        return obj.pk if obj else {"ref": k}

    def guests_plan(self):
        c = self.payload["config"]
        guests = self.payload["guests"]
        names = Counter(g["name"].casefold() for g in guests)
        macs = Counter(n["mac"] for g in guests for n in g["nics"].values())
        for data in guests:
            gid = data["id"]
            try:
                require(names[data["name"].casefold()] == 1, "nom invité répété")
                g = deepcopy(data)
                if g.get("memory_bytes"):
                    g["resources"]["memory"] = round(g["memory_bytes"] / settings.RAM_BASE_UNIT**2)
                for n in g["nics"].values():
                    require(macs[n["mac"]] == 1, "MAC répétée")
                    n["addresses"] = []
                item = dict(config=c, guests=[g], previous=self.payload.get("previous", {}))
                phase = reconcile_one(item)
                require(not phase["conflicts"], ", ".join(phase["conflicts"]))
                vm = VM.objects.get(pk=phase["matched"]) if phase["matched"] else None
                if vm:
                    self.match(key("vm", gid), vm)
                else:
                    require(key("vm", gid) not in self.old, "VM gérée disparue")
                if not vm and "vm" not in self.only:
                    self.skip(gid, "VM à créer d'abord")
                    continue
                if vm and self.old.get(key("vm", gid), {}).get("identity"):
                    require(self.owned(key("vm", gid), vm), "identité de la VM divergente")
                if vm and not c["guests"].get(gid):
                    require(STATE.search(vm.comments), "ancienne VM sans état signé, lier son ID")
                if "vm" in self.only:
                    for change in phase["changes"]:
                        if change.get("create") == "vminterface":
                            require(
                                key("nic", gid, change["name"]) not in self.old,
                                "interface gérée disparue ou renommée",
                            )
                    changes = deepcopy(phase["changes"])
                    for op in changes:
                        if op.get("update"):
                            op["before"] = {k: scalar(getattr(vm, k)) for k in op["values"]}
                    self.changes.extend(changes)
                    if changes:
                        self.guest_job(gid, item, phase)
                    self.observe(
                        key("vm", gid),
                        "vm",
                        "pve",
                        dict(
                            node=g.get("node"), identity=g.get("identity"), resources=g["resources"]
                        ),
                    )
                self.guests[gid] = data
                self.vms[gid] = vm or {"ref": key("vm", gid)}
                if vm:
                    self.links[gid] = vm.pk
                for iface, details in g["nics"].items():
                    k = key("nic", gid, iface)
                    if "vm" in self.only:
                        self.observe(
                            k,
                            "vm",
                            "pve",
                            dict(
                                mac=details["mac"],
                                bridge=details.get("bridge"),
                                mtu=details.get("mtu"),
                            ),
                        )
                    nic = (
                        one(NIC.objects.filter(virtual_machine=vm, name__iexact=iface))
                        if vm
                        else None
                    )
                    if nic:
                        self.nics[gid, iface] = self.match(k, nic)
                        if self.owned(k, nic):
                            self.owned_nics.add((gid, iface))
                    elif "vm" in self.only:
                        self.nics[gid, iface] = {"ref": k}
                        self.owned_nics.add((gid, iface))
            except ERRORS as exc:
                self.guard(gid, exc)

    def guest_job(self, gid, item, phase):
        def save():
            reconcile_one(dict(item, approve=phase["digest"]))
            vm = (
                VM.objects.get(pk=phase["matched"])
                if phase["matched"]
                else VM.objects.get(
                    comments__contains=f"<!-- pve-inventory:{item['config']['cluster_name']}:{gid} -->"
                )
            )
            self.links[gid] = self.ids[key("vm", gid)] = vm.pk
            signed = STATE.search(vm.comments)
            if signed:
                from ownership import SIGN

                self.states[key("vm", gid)] = self.states.get(key("vm", gid), {}) | dict(
                    owner="inventory",
                    identity=proof(vm),
                    last=SIGN.unsign_object(signed.group(1))["fields"],
                )
            for change in phase["changes"]:
                if change.get("create") == "vminterface":
                    nic = NIC.objects.get(virtual_machine=vm, name=change["name"])
                    k = key("nic", gid, nic.name)
                    self.ids[k] = nic.pk
                    self.states[k] = dict(
                        identity=proof(nic), owner="inventory", last={"mac": change["mac"]}
                    )

        self.jobs.append((key("vm", gid), save))

    def disk_plan(self):
        shared = Counter(
            d["volume"]
            for g in self.guests.values()
            for d in g["drives"].values()
            if d["class"] in self.options["disk_classes"]
        )
        for gid, g in self.guests.items():
            try:
                self.disk_group(gid, g, shared)
            except ERRORS as e:
                self.guard(key("disks", gid), e)

    def disk_group(self, gid, g, shared):
        vm = self.vms[gid]
        pk = value(vm)
        old = {
            k: x
            for k, x in self.old.items()
            if x.get("guest") == gid
            and x.get("identity")
            and x["identity"][0] == VirtualDisk._meta.label
        }
        existing = (
            {d.pk: d for d in VirtualDisk.objects.filter(virtual_machine=vm)}
            if isinstance(vm, VM)
            else {}
        )
        require(
            not isinstance(vm, VM)
            or vm.disk == (sum(d.size for d in existing.values()) if existing else None),
            "total de disque manuel ou incohérent",
        )
        require(
            set(existing) == {r["identity"][1] for r in old.values()}
            and all(self.owned(k, existing[x["identity"][1]]) for k, x in old.items()),
            "disques manuels ou état de propriété manquant",
        )
        candidates = []
        used = set()
        serials = Counter(d["serial"] for d in g["drives"].values() if d["serial"])
        aliases = {
            r["volume"]: r["alias"] for r in self.options["storage"] if str(r["vmid"]) == gid
        }
        for slot, d in g["drives"].items():
            if d["class"] not in self.options["disk_classes"] or not d["bytes"]:
                self.skip(
                    key("disk", gid, slot),
                    "catégorie exclue ou taille inconnue",
                    category=d["class"],
                )
                continue
            vol = d["volume"]
            serial = d["serial"]
            require(
                shared[vol] == 1 and (not serial or serials[serial] == 1),
                "volume partagé ou série en double",
            )
            hits = [
                k
                for k, x in old.items()
                if vol == x["volume"]
                or (serial and serial == x["serial"])
                or aliases.get(vol) == x["volume"]
            ]
            require(len(hits) <= 1, "déplacement ambigu")
            k = hits[0] if hits else key("disk", gid, vol)
            require(k not in used, "deux disques pour la même identité")
            used.add(k)
            candidates.append((k, d, slot))
        vanished = set(old) - used
        self.missing.extend(sorted(vanished))
        require(
            not vanished or not (used - set(old)),
            "volume déplacé ou remplacé, confirmer par storage",
        )
        for k, d, slot in candidates:
            self.observe(k, "disks", "pve", d | dict(slot=slot))
            previous = old.get(k)
            name = "pve-" + digest(k)[:18]
            obj = existing[previous["identity"][1]] if previous else None
            size = (d["bytes"] + settings.DISK_BASE_UNIT**2 - 1) // settings.DISK_BASE_UNIT**2
            fields = dict(size=size, description=(slot + " • " + d["volume"])[:200])
            if previous:
                require(
                    all(scalar(getattr(obj, f)) == v for f, v in previous["last"].items()),
                    "disque modifié manuellement",
                )
                require(
                    not previous["serial"] or previous["serial"] == d["serial"],
                    "série du disque modifiée",
                )
                require(
                    d["bytes"] >= previous["capacity"] and size >= obj.size,
                    "diminution ou unité modifiée",
                )
            else:
                fields.update(virtual_machine_id=pk, name=name)
            self.write(
                k,
                VirtualDisk,
                fields,
                obj,
                meta=dict(volume=d["volume"], guest=gid, serial=d["serial"], capacity=d["bytes"]),
            )

    def result(self):
        for k, x in self.old.items():
            if (
                x.get("category") in self.only
                and k not in self.seen
                and x.get("category") in ("ip", "topology", "devices", "cables")
            ):
                self.missing.append(k)
        report = dict(
            categories=sorted(self.only),
            policy=self.payload["policy"],
            changes=self.changes,
            existing=self.existing,
            conflicts=self.conflicts,
            ignored=self.ignored,
            missing=sorted(set(self.missing)),
            observations=self.seen,
            guests=self.payload["guests"],
            sources=self.sources,
            fabric=self.payload.get("fabric", []),
            disk_base=settings.DISK_BASE_UNIT,
            ram_base=settings.RAM_BASE_UNIT,
            owner_digest=digest(self.old),
        )
        token = digest(report)
        approved = self.payload.get("approve")
        auto = self.payload.get("automatic")
        if approved:
            require(not auto and token == approved, "Plan périmé, données ou périmètre modifiés")
        failed = []
        if approved or auto:
            for label, job in self.jobs:
                try:
                    with transaction.atomic():
                        job()
                except ERRORS as exc:
                    if not auto:
                        raise
                    failed.append(label)
                    self.guard(label, exc)
            now = self.payload["now"]
            for op in self.changes:
                k = op.get("key")
                if not k or k in failed:
                    continue
                state = self.states.setdefault(k, {})
                state.setdefault("first_applied", now)
                state.update(owner="inventory", last_applied=now)
                if "last" not in state:
                    state["last"] = {f: self.resolve(v) for f, v in op["values"].items()}
            for k, x in self.seen.items():
                state = self.states.setdefault(k, {})
                state.setdefault("first_seen", now)
                state.setdefault("owner", "observation")
                state.update(x, last_seen=now, missing=False)
            for k in self.missing:
                if k in self.states:
                    self.states[k]["missing"] = True
        if failed:
            report["changes"] = [
                op for op in self.changes if op.get("key", key("vm", op.get("vmid"))) not in failed
            ]
        return dict(
            report,
            failed_jobs=failed,
            digest=token,
            states=self.states,
            links=self.links,
            inventoried=sorted(self.links),
        )


def reconcile(p):
    from routing import ipam
    from topology import physical

    with transaction.atomic():
        with connection.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout='8s'")
            if p.get("approve") or p.get("automatic"):
                tables = sorted({connection.ops.quote_name(m._meta.db_table) for m in MODELS})
                cur.execute("LOCK TABLE " + ", ".join(tables) + " IN SHARE ROW EXCLUSIVE MODE")
            else:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        plan = Plan(p)
        if plan.only & {"vm", "ip", "primary", "disks", "vlans", "prefixes"}:
            plan.guests_plan()
        if "disks" in plan.only:
            plan.disk_plan()
        if plan.only & {"devices", "vlans", "topology", "cables"}:
            physical(plan)
        if plan.only & {"vrfs", "vlans", "prefixes", "ip", "primary"}:
            ipam(plan)
        return plan.result()
