"""Plan transactionnel NetBox. Créations et mise à jour des seuls champs détenus."""

import ipaddress

from common import Failure, digest, require
from dcim.models import MACAddress
from django.contrib.contenttypes.models import ContentType
from django.db import connection, transaction
from ipam.models import VRF, IPAddress
from ownership import desired, encode, marker_state, owned_changes
from virtualization.models import Cluster
from virtualization.models import VirtualMachine as VM
from virtualization.models import VMInterface as NIC


def vrf_for(address, mapping):
    matches = [
        (ipaddress.ip_network(n).prefixlen, v)
        for n, v in mapping.items()
        if address in ipaddress.ip_network(n)
    ]
    return max(matches)[1] if matches else None


def reconcile_one(payload):
    c = payload["config"]
    guests = payload["guests"]
    approved = payload.get("approve")
    plan = []
    pending = []
    used_ip = set()
    reserved = set()
    block = []
    vm = None

    def op(model, **kwargs):
        plan.append({"create": model, **kwargs})

    with transaction.atomic():
        cluster = Cluster.objects.get(pk=c["netbox_cluster_id"])
        vctype = ContentType.objects.get_for_model(NIC)
        for g in guests:
            gid = g["id"]
            target = c["guests"].get(gid, 0)
            marker = f"<!-- pve-inventory:{c['cluster_name']}:{gid} -->"
            vm = None
            name = g["name"]
            marker_rows = list(VM.objects.filter(comments__contains=marker)[:2])
            named = list(VM.objects.filter(name__iexact=name).order_by("pk")[:2])
            matches = []
            if target:
                matches = list(VM.objects.filter(pk=target))
            elif len(marker_rows) == 1:
                matches = marker_rows
            if (
                len(marker_rows) > 1
                or (target and not matches)
                or (
                    matches
                    and (
                        matches[0].cluster_id != cluster.pk
                        or (
                            "<!-- pve-inventory:" in matches[0].comments
                            and marker not in matches[0].comments
                        )
                        or (marker_rows and marker_rows != matches)
                    )
                )
                or (named and named != matches)
                or name.casefold() in reserved
            ):
                block.append(f"{gid}: identité VM ambiguë ({name})")
                continue
            reserved.add(name.casefold())
            vm = matches[0] if matches else None
            expected_pk = payload.get("previous", {}).get(gid)
            require(
                not expected_pk or vm and vm.pk == expected_pk,
                "Ancienne liaison NetBox absente ou différente",
            )
            if vm is None:
                op("virtualmachine", vmid=gid, name=name, cluster=cluster.pk, kind=g["kind"])
                values = desired(g, c)
                plan[-1]["values"] = values
                pending.append(("vm", gid, {"guest": g, "values": values, "marker": marker}))
            else:
                changes, comments = owned_changes(vm, g, c, marker)
                if comments is not None:
                    plan.append(
                        {
                            "update": "virtualmachine",
                            "id": vm.pk,
                            "vmid": gid,
                            "values": changes,
                            "node": g.get("node"),
                        }
                    )
                    pending.append(
                        ("update", gid, {"vm": vm, "values": changes, "comments": comments})
                    )
            for iface, details in sorted(g["nics"].items()):
                nickey = (gid, iface)
                possible = (
                    list(NIC.objects.filter(virtual_machine=vm, name__iexact=iface)[:2])
                    if vm
                    else []
                )
                require(len(possible) <= 1, "Interfaces homonymes")
                nic = possible[0] if possible else None
                mac = list(MACAddress.objects.filter(mac_address=details["mac"])[:2])
                goodmac = (
                    nic
                    and len(mac) == 1
                    and mac[0].assigned_object_type_id == vctype.pk
                    and mac[0].assigned_object_id == nic.pk
                )
                if mac and not goodmac:
                    block.append(f"{gid}/{iface}: MAC déjà affectée ou ambiguë")
                    continue
                if nic and not goodmac:
                    block.append(f"{gid}/{iface}: interface existante sans MAC concordante")
                    continue
                if ("mac", details["mac"]) in used_ip:
                    block.append(f"{gid}/{iface}: MAC répétée dans le lot")
                    continue
                used_ip.add(("mac", details["mac"]))
                if nic is None:
                    op("vminterface", vmid=gid, name=iface, mac=details["mac"])
                    pending.append(
                        ("nic", nickey, {"vm": vm, "name": iface, "mac": details["mac"]})
                    )
                for value in details["addresses"]:
                    addr = ipaddress.ip_interface(value)
                    vrf = vrf_for(addr.ip, c["vrfs"])
                    if vrf is None:
                        plan.append({"skip": "réseau sans correspondance VRF", "address": value})
                        continue
                    if vrf:
                        VRF.objects.get(pk=vrf)
                    ipkey = (vrf, str(addr.ip))
                    require(ipkey not in used_ip, f"IP source ambiguë {ipkey}")
                    used_ip.add(ipkey)
                    # PostgreSQL host() ignore le masque. Une IP affectée ailleurs ne change jamais de propriétaire.
                    rows = list(
                        IPAddress.objects.extra(
                            where=["host(address)=%s"], params=[str(addr.ip)]
                        ).filter(vrf_id=vrf or None)[:2]
                    )
                    same = (
                        nic
                        and len(rows) == 1
                        and rows[0].assigned_object_type_id == vctype.pk
                        and rows[0].assigned_object_id == nic.pk
                    )
                    if rows:
                        if not same:
                            block.append(
                                f"{gid}/{iface}: IP existante ou ambiguë {addr.ip}, VRF {vrf}"
                            )
                        continue
                    op("ipaddress", vmid=gid, interface=iface, address=value, vrf=vrf)
                    pending.append(
                        ("ip", nickey, {"nic": nic, "vrf_id": vrf or None, "address": value})
                    )
        report = {
            "cluster": cluster.pk,
            "guests": guests,
            "bindings": c["guests"],
            "matched": vm.pk if vm else None,
            "vrfs": c["vrfs"],
            "changes": plan,
            "conflicts": block,
        }
        token = digest(report)
        if approved:
            require(not block and approved == token, "Plan périmé, non approuvé ou conflictuel")
            vms = {}
            nics = {}

            def create(model, **fields):
                obj = model(**fields)
                obj.full_clean()
                obj.save(force_insert=True)
                return obj

            for typ, key, fields in pending:
                if typ == "vm":
                    vm = create(
                        VM, cluster_id=cluster.pk, comments=fields["marker"], **fields["values"]
                    )
                    vm.snapshot()
                    vm.comments += "\n" + encode(
                        marker_state(fields["guest"], fields["values"], vm.pk)
                    )
                    vm.save(update_fields=["comments"])
                    vms[key] = vm
                elif typ == "update":
                    vm = fields["vm"]
                    vm.snapshot()
                    for name, v in fields["values"].items():
                        setattr(vm, name, v)
                    vm.comments = fields["comments"]
                    vm.full_clean()
                    vm.save(
                        update_fields=[
                            "comments",
                            "last_updated",
                            *[k.removesuffix("_id") for k in fields["values"]],
                        ]
                    )
                elif typ == "nic":
                    nic = create(
                        NIC, virtual_machine=fields["vm"] or vms[key[0]], name=fields["name"]
                    )
                    nics[key] = nic
                    create(
                        MACAddress,
                        mac_address=fields["mac"],
                        assigned_object_type=vctype,
                        assigned_object_id=nic.pk,
                    )
                else:
                    nic = fields.pop("nic") or nics[key]
                    create(
                        IPAddress, **fields, assigned_object_type=vctype, assigned_object_id=nic.pk
                    )
        return {"digest": token, **report}


def reconcile(payload):
    """Lot manuel atomique ou traitement autorisé avec un point de sauvegarde par invité."""
    from collections import Counter

    from django.core.exceptions import ObjectDoesNotExist, ValidationError
    from django.db import IntegrityError

    cfg = payload["config"]
    guests = payload["guests"]
    automatic = payload.get("automatic", False)
    approved = payload.get("approve")
    writing = automatic or bool(approved)
    blocked = list(payload.get("failures", []))
    candidates = []
    names = Counter(g["name"].casefold() for g in guests)

    def keys(g):
        for info in g["nics"].values():
            yield ("mac", info["mac"])
            for val in info["addresses"]:
                addr = ipaddress.ip_interface(val).ip
                vrf = vrf_for(addr, cfg["vrfs"])
                if vrf is not None:
                    yield (vrf, str(addr))

    identities = Counter(key for g in guests for key in keys(g))
    failures = (Failure, ValueError, ValidationError, ObjectDoesNotExist, IntegrityError)
    with transaction.atomic():
        with connection.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout='8s'")
            cur.execute(
                "LOCK TABLE virtualization_virtualmachine, virtualization_vminterface, virtualization_cluster, dcim_macaddress, ipam_ipaddress, ipam_vrf IN SHARE ROW EXCLUSIVE MODE"
                if writing
                else "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
            )
        cluster = Cluster.objects.get(pk=cfg["netbox_cluster_id"])
        for g in guests:
            gid = g["id"]
            if names[g["name"].casefold()] > 1 or any(identities[k] > 1 for k in keys(g)):
                blocked.append(f"{gid}: nom, IP ou MAC en double dans le lot")
                continue
            item = {"config": cfg, "guests": [g], "previous": payload.get("previous", {})}
            try:
                phase = reconcile_one(item)
                if phase["conflicts"]:
                    blocked.extend(phase["conflicts"])
                else:
                    candidates.append((item, phase))
            except failures as exc:
                blocked.append(
                    f"{gid}: "
                    + (
                        str(exc)
                        if isinstance(exc, Failure)
                        else "identité ou validation incompatible"
                    )
                )
        report = {
            "cluster": cluster.pk,
            "cluster_name": cfg["cluster_name"],
            "guests": guests,
            "bindings": cfg["guests"],
            "vrfs": cfg["vrfs"],
            "nodes": cfg.get("nodes", {}),
            "changes": [op for _, part in candidates for op in part["changes"]],
            "conflicts": blocked,
            "matches": [part["matched"] for _, part in candidates],
            "missing": payload.get("missing", []),
        }
        result = {"digest": digest(report), **report}
        if approved:
            require(
                not automatic
                and not blocked
                and not report["missing"]
                and approved == result["digest"],
                "Plan périmé, non approuvé ou conflictuel",
            )
        success = []
        completed = []
        if writing:
            links = {}
            for item, part in candidates:
                try:
                    if any("skip" not in o for o in part["changes"]):
                        with transaction.atomic():
                            reconcile_one(dict(item, approve=part["digest"]))
                    gid = item["guests"][0]["id"]
                    links[gid] = (
                        part["matched"]
                        or VM.objects.get(
                            comments__contains=f"<!-- pve-inventory:{cfg['cluster_name']}:{gid} -->"
                        ).pk
                    )
                    success.append(gid)
                    completed.extend(part["changes"])
                except failures as exc:
                    if not automatic:
                        raise
                    blocked.append(
                        item["guests"][0]["id"] + ": validation refusée " + type(exc).__name__
                    )
            result.update(inventoried=success, changes=completed, links=links)
        return result
