"""Plan transactionnel NetBox. Seuls de nouveaux enregistrements sont créés."""

import ipaddress

from common import digest, require
from dcim.models import MACAddress
from django.contrib.contenttypes.models import ContentType
from django.db import connection, transaction
from ipam.models import VRF, IPAddress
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


def reconcile(payload):
    c = payload["config"]
    guests = payload["guests"]
    approved = payload.get("approve")
    plan = []
    pending = []
    used_ip = set()
    reserved = set()
    block = []

    def op(model, **kwargs):
        plan.append({"create": model, **kwargs})

    with transaction.atomic():
        with connection.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout='8s'")
            # Empêche une modification concurrente du nom, de la MAC, de la VRF ou de l'affectation IP entre relecture et commit.
            cur.execute(
                "LOCK TABLE virtualization_virtualmachine, virtualization_vminterface, virtualization_cluster, dcim_macaddress, ipam_ipaddress, ipam_vrf IN SHARE ROW EXCLUSIVE MODE"
                if approved
                else "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
            )
        cluster = Cluster.objects.get(pk=c["netbox_cluster_id"])
        vctype = ContentType.objects.get_for_model(NIC)
        for g in guests:
            gid = g["id"]
            target = c["guests"][gid]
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
                        or matches[0].name.casefold() != name.casefold()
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
            if vm is None:
                op("virtualmachine", vmid=gid, name=name, cluster=cluster.pk, kind=g["kind"])
                pending.append(
                    ("vm", gid, {"name": name, "cluster_id": cluster.pk, "comments": marker})
                )
            for iface, details in sorted(g["nics"].items()):
                nickey = (gid, iface)
                nic = NIC.objects.filter(virtual_machine=vm, name=iface).first() if vm else None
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
                    vms[key] = create(VM, **fields)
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
