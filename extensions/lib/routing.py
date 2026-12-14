"""Rapprochement IPAM. Clés composées, réseaux explicites et références à résoudre."""

import ipaddress as ip
from collections import Counter, defaultdict
from fnmatch import fnmatchcase

from common import Failure, canonical, require
from dcim.models import Interface, Site
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from inventory import vrf_for
from ipam.models import VLAN, VRF, IPAddress, Prefix, Role, VLANGroup
from planner import ERRORS, key, one, value
from probes import context, usable
from virtualization.models import VirtualMachine as VM
from virtualization.models import VMInterface as NIC


def routers(p):
    table = {"global": None}
    for r in p.options["routing"]:
        k = key("vrf", r["key"])
        try:
            q = Q(pk=r["id"]) if r.get("id") else Q(rd=r["rd"])
            obj = one(VRF.objects.filter(q | Q(name__iexact=r["name"])))
            p.observe(k, "vrfs", "toml", r)
            if obj:
                require(
                    obj.name == r["name"]
                    and obj.pk == r.get("id", obj.pk)
                    and obj.rd == r.get("rd", obj.rd),
                    "nom, ID ou RD divergent",
                )
                table[r["key"]] = p.match(k, obj).pk
            elif "id" in r:
                raise Failure("ID de VRF absent")
            elif "vrfs" in p.only:
                table[r["key"]] = p.write(k, VRF, {f: v for f, v in r.items() if f != "key"})
            else:
                p.skip(k, "créer la VRF au préalable")
        except ERRORS as e:
            p.guard(k, e)
    return table


def vkey(r, vid=None):
    return key("vlan", r.get("group", 0), r.get("site", 0), vid or r["vid"])


def route(p, routes, ctx, addr):
    if "vrf" in ctx:
        require(ctx["vrf"] in routes, "VRF non résolue")
        return routes[ctx["vrf"]]
    vid = vrf_for(addr, p.payload["config"]["vrfs"])
    known = {n["vrf"] for n in p.options["subnet"] if addr in ip.ip_network(n["prefix"])}
    require(
        len(known) <= 1 and all(k in routes and routes[k] == (vid or None) for k in known),
        "réseau déclaré dans un autre contexte, préciser le bridge et la VRF",
    )
    require(vid is not None, "contexte VRF inconnu")
    if vid:
        require(VRF.objects.filter(pk=vid).exists(), "VRF de site absente")
    return vid or None


def infer(p, routes):
    nets = []
    vlans = list(p.options["vlan"])
    ports = []
    ips = []
    for r in p.options["subnet"]:
        if r["vrf"] in routes:
            nets.append((routes[r["vrf"]], r, "déclaration"))
        else:
            p.skip(r["prefix"], "VRF non résolue")

    def vlan(src, vid, name=None):
        require(1 <= vid <= 4094, "VID hors limites")
        ctx = context(p.options, src | dict(vid=vid))
        if not (ctx.get("site") or ctx.get("group")):
            p.skip(vkey({}, vid), "VLAN sans site ni groupe", source=src)
            return ctx, None
        event = {f: ctx[f] for f in ("site", "group") if f in ctx} | dict(vid=vid)
        if name:
            event["name"] = name
        vlans.append(event)
        return ctx, vkey(ctx, vid)

    def visit(src, nic, native, trunks, ref, tagged_name=None):
        label = key("interface", *ref)
        ctx, untag = vlan(src, native, tagged_name) if native else (context(p.options, src), None)
        tagged = [vlan(src, v)[1] for v in trunks]
        require(not native or native not in trunks, "VLAN natif également tagué")
        if native or tagged:
            if (not native or untag) and all(tagged):
                ports.append((ref, untag, tagged))
            else:
                p.skip(label, "trunk incomplet")
        if not p.only & {"ip", "primary", "prefixes"}:
            return
        for a in nic.get("addresses", []):
            addr = ip.ip_interface(a)
            if addr.network.prefixlen == 0:
                p.skip(label, "masque nul", address=a)
                continue
            if not usable(addr.ip) or any(
                addr.ip in ip.ip_network(net) for net in p.options["exclude_networks"]
            ):
                p.skip(label, "plage exclue", address=a)
                continue
            if a in nic.get("disputed", []):
                p.conflicts.append(label + " intention et adresse courante divergentes " + a)
                continue
            try:
                vrf = route(p, routes, ctx, addr.ip)
            except Failure as e:
                p.skip(label, str(e), address=a, proposal=str(addr.network))
                continue
            if ref[0] == "vm":
                ips.append((ref[1:], nic, addr, vrf, native))
            if "prefixes" not in p.only:
                continue
            if addr.network.prefixlen in (0, addr.max_prefixlen):
                p.skip(label, "masque hôte ou route par défaut, préfixe non déduit", address=a)
                continue
            net = {
                "prefix": str(addr.network),
                **{k: ctx[k] for k in ("site", "group") if k in ctx},
            }
            if untag:
                net["vid"] = native
            gw = nic.get("config", {}).get("gw" if addr.version == 4 else "gw6")
            if gw and ip.ip_address(gw) in addr.network:
                net["gateway"] = gw
            if "prefixes" in p.only and "vrf" not in ctx:
                if not any(
                    ip.ip_network(n).version == addr.version
                    and addr.network.subnet_of(ip.ip_network(n))
                    and (v or None) == vrf
                    for n, v in p.payload["config"]["vrfs"].items()
                ):
                    p.skip(label, "réseau plus large que l'autorisation", proposal=net)
                    continue
            nets.append((vrf, net, label))

    for g in p.payload["guests"]:
        for name, nic in g["nics"].items():
            label = key(g["id"], name)
            if any(
                fnmatchcase(x, pat)
                for pat in p.options["exclude_interfaces"]
                for x in (name, nic.get("guest_name") or "", label)
            ):
                p.skip(label, "interface exclue")
                continue
            for addr in nic.get("insufficient", []):
                p.skip(label, "masque absent", address=addr)
            for a in sorted(set(nic.get("evidence", {})) - set(nic["addresses"])):
                p.skip(label, "preuve externe isolée", address=a)
            try:
                sdn = nic.get("sdn", {})
                tag = int(nic.get("tag", sdn.get("vlan", 0)))
                require(
                    not ("tag" in nic and "vlan" in sdn and tag != int(sdn["vlan"])),
                    "double marquage incertain",
                )
                tags = [int(v) for v in nic.get("trunks", "").split(";") if v]
                visit(
                    dict(bridge=nic.get("bridge"), interface=name),
                    nic,
                    tag,
                    tags,
                    ("vm", g["id"], name),
                )
            except ERRORS as e:
                p.guard(label, e)
    for d in p.sources.get("devices", []):
        src = {"device": d["key"]}
        for vid, name in d["vlans"].items():
            try:
                vlan(src, int(vid), name)
            except ERRORS as e:
                p.guard(d["key"], e)
        for iface, info in d["ports"].items():
            try:
                visit(
                    src | dict(interface=iface),
                    info,
                    int(info.get("native", 0)),
                    list(map(int, info.get("trunks", []))),
                    ("device", d["key"], iface),
                )
            except ERRORS as e:
                p.guard(d["key"] + "/" + iface, e)
    for node, interfaces in p.sources.get("host_networks", {}).items():
        for iface in interfaces:
            try:
                src = dict(
                    bridge=iface.get("vlan-raw-device", iface["iface"]), interface=iface["iface"]
                )
                tag = int(iface.get("vlan-id", 0))
                ctx, link = vlan(src, tag) if tag else (context(p.options, src), None)
                if "vrf" not in ctx:
                    continue
                for field in ("cidr", "cidr6"):
                    if field not in iface or "/" not in iface[field]:
                        continue
                    a = ip.ip_interface(iface[field])
                    if not usable(a.ip) or a.network.prefixlen in (0, a.max_prefixlen):
                        continue
                    subnet = {
                        "prefix": str(a.network),
                        **{k: ctx[k] for k in ("site", "group") if k in ctx},
                    }
                    if link:
                        subnet["vid"] = tag
                    nets.append((route(p, routes, ctx, a.ip), subnet, "pve/" + node))
            except ERRORS as e:
                p.guard(node, e)
    for n in p.payload.get("fabric", []):
        try:
            src = {"bridge": n["bridge"]}
            # Un alias de VNet n'est pas nécessairement le nom d'un VLAN.
            ctx, label = (
                vlan(src, int(n["tag"]))
                if n.get("type") == "vlan" and n.get("tag")
                else (context(p.options, src), None)
            )
            for ev in n.get("networks", []):
                subnet = ip.ip_network(ev["cidr"])
                vrf = route(p, routes, ctx, subnet.network_address)
                row = {"prefix": str(subnet), **{k: ctx[k] for k in ("site", "group") if k in ctx}}
                if label:
                    row["vid"] = int(n["tag"])
                if ev.get("gateway"):
                    row["gateway"] = ev["gateway"]
                nets.append((vrf, row, "sdn"))
        except ERRORS as e:
            p.guard(n["bridge"], e)
    return vlans, nets, ports, ips


def switches(p, rows):
    mapping = {}
    p.vlan_sites = {}
    unique = defaultdict(list)
    locations = defaultdict(set)
    for r in rows:
        if r.get("group"):
            locations[r["group"], r["vid"]].add(r.get("site"))
        unique[vkey(r)].append(r)
    for k, events in sorted(unique.items()):
        try:
            r = events[0]
            names = {e["name"] for e in events if e.get("name")}
            p.observe(k, "vlans", "réseau", events)
            require(len(names) <= 1, "noms de VLAN contradictoires")
            site, group = r.get("site"), r.get("group")
            if group:
                require(
                    len(locations[group, r["vid"]]) == 1,
                    "plusieurs sites pour le même VID dans un groupe",
                )
            if site:
                Site.objects.get(pk=site)
            direct_site = site
            if group:
                gr = VLANGroup.objects.get(pk=group)
                if site and gr.scope_type_id == ContentType.objects.get_for_model(Site).pk:
                    require(gr.scope_id == site, "groupe hors site")
                    direct_site = None
            q = VLAN.objects.filter(vid=r["vid"], group_id=group)
            if not group:
                q = q.filter(site_id=site)
            obj = one(q)
            if obj:
                require(
                    (not names or obj.name in names) and (not site or obj.site_id in (None, site)),
                    "VLAN documenté différent",
                )
                mapping[k] = p.match(k, obj).pk
                p.vlan_sites[k] = obj.site_id
            elif not names:
                p.skip(k, "nom de VLAN absent")
            elif "vlans" in p.only:
                p.vlan_sites[k] = direct_site
                values = dict(
                    site_id=direct_site, group_id=group, vid=r["vid"], name=next(iter(names))
                )
                mapping[k] = p.write(
                    k, VLAN, values | {x: r[x] for x in ("description", "status") if x in r}
                )
            else:
                p.skip(k, "VLAN à créer au préalable")
        except ERRORS as e:
            p.guard(k, e)
    return mapping


def prefixes(p, mapping, rows):
    groups = defaultdict(list)
    for vrf, r, source in rows:
        net = ip.ip_network(r["prefix"])
        groups[key("prefix", canonical(vrf), net)].append((vrf, r, source))
    reserved = [
        (v, ip.ip_network(r["prefix"]))
        for v, r, _ in rows
        if r.get("status") in ("reserved", "deprecated")
    ]
    for k, events in sorted(groups.items()):
        try:
            vrf, r, _ = events[0]
            subnet = ip.ip_network(r["prefix"])
            require(
                not any(
                    v == vrf
                    and parent.version == subnet.version
                    and parent != subnet
                    and subnet.subnet_of(parent)
                    for v, parent in reserved
                ),
                "parent réservé ou obsolète dans le même lot",
            )
            all_fields = {}
            for _, x, _ in events:
                for f in ("site", "group", "vid", "role", "gateway", "status", "description"):
                    if f in x:
                        require(
                            all_fields.setdefault(f, x[f]) == x[f],
                            f + " contradictoire sur le même réseau",
                        )
            p.observe(
                k,
                "prefixes",
                sorted({e[2] for e in events}),
                dict(prefix=str(subnet), vrf=vrf, **all_fields),
            )
            values = {"prefix": str(subnet), "vrf_id": vrf}
            if all_fields.get("vid"):
                require(vkey(all_fields) in mapping, "VLAN du préfixe non résolu")
                values["vlan_id"] = mapping[vkey(all_fields)]
            if "gateway" in all_fields:
                require(ip.ip_address(all_fields["gateway"]) in subnet, "passerelle hors du réseau")
            if "role" in all_fields:
                values["role_id"] = Role.objects.get(pk=all_fields["role"]).pk
            if "site" in all_fields:
                values.update(
                    scope_type_id=ContentType.objects.get_for_model(Site).pk,
                    scope_id=Site.objects.get(pk=all_fields["site"]).pk,
                )
            if not isinstance(vrf, dict):
                q = Prefix.objects.filter(vrf_id=vrf)
                obj = one(q.filter(prefix=str(subnet)))
                if obj:
                    p.match(k, obj)
                    require(
                        all(getattr(obj, x) == v for x, v in values.items() if x.endswith("_id")),
                        "préfixe existant avec association différente",
                    )
                    continue
                require(
                    not q.filter(
                        prefix__net_contains=str(subnet), status__in=["reserved", "deprecated"]
                    ).exists(),
                    "parent réservé ou obsolète",
                )
            if "prefixes" in p.only:
                p.write(
                    k,
                    Prefix,
                    values
                    | {x: all_fields[x] for x in ("description", "status") if x in all_fields},
                )
        except ERRORS as e:
            p.guard(k, e)


def attach(p, ports, mapping):
    for (kind, gid, name), native, trunks in ports:
        k = key("vlans", kind, gid, name)
        try:
            obj = (p.nics if kind == "vm" else p.ports).get((gid, name))
            if not obj:
                continue
            require(
                (not native or native in mapping) and all(t in mapping for t in trunks),
                "liste VLAN incomplète",
            )
            if kind == "vm":
                site = getattr(p.vms[gid], "site_id", None)
                require(
                    all(p.vlan_sites[k] in (None, site) for k in [native, *trunks] if k),
                    "VLAN de site incompatible avec la VM, utiliser un groupe de site",
                )
            vid = mapping.get(native)
            tags = [mapping[t] for t in trunks]
            require(len({canonical(x) for x in tags}) == len(tags), "trunk en double")
            mode = "tagged" if tags else "access"
            if not isinstance(obj, dict):
                if obj.mode or obj.untagged_vlan_id or obj.tagged_vlans.exists():
                    require(
                        not any(isinstance(t, dict) for t in tags)
                        and obj.mode == mode
                        and obj.untagged_vlan_id == vid
                        and set(obj.tagged_vlans.values_list("pk", flat=True)) == set(tags),
                        "association VLAN divergente conservée",
                    )
                    continue
            if (gid, name) not in (p.owned_nics if kind == "vm" else p.owned_ports):
                p.skip(k, "port manuel sans autorisation de modification")
                continue
            require(k not in p.old, "association retirée manuellement")
            p.changes.append(
                dict(
                    update="port.vlans",
                    key=k,
                    id=value(obj),
                    before={"mode": "", "untagged": None, "tags": []},
                    values=dict(mode=mode, untagged=vid, tags=tags),
                )
            )

            def save(obj=value(obj), kind=kind, mode=mode, vid=vid, tags=tags):
                port = (NIC if kind == "vm" else Interface).objects.get(pk=p.resolve(obj))
                require(
                    not port.mode and not port.untagged_vlan_id and not port.tagged_vlans.exists(),
                    "port renseigné",
                )
                port.snapshot()
                port.mode = mode
                port.untagged_vlan_id = p.resolve(vid)
                port.full_clean()
                port.save()
                if tags:
                    port.tagged_vlans.set([p.resolve(x) for x in tags])

            p.jobs.append((k, save))
        except ERRORS as e:
            p.guard(k, e)


def addresses(p, rows, routes):
    ct = ContentType.objects.get_for_model(NIC).pk
    hosts = Counter((canonical(vrf), str(a.ip)) for _, _, a, vrf, _ in rows)
    primary = defaultdict(list)
    assigned = defaultdict(list)
    denied = set()
    for (gid, name), info, addr, vrf, vid in rows:
        logical = next((k for k, v in routes.items() if v == vrf), canonical(vrf))
        k = key("ip", gid, name, logical, addr.ip)
        try:
            require(hosts[canonical(vrf), str(addr.ip)] == 1, "IP ou masque en conflit à la source")
            nic = p.nics.get((gid, name))
            require(nic, "interface non résolue, importer les VM")
            p.observe(
                k,
                "ip",
                sorted(set(info["evidence"][str(addr)])),
                dict(address=str(addr), mac=info["mac"], vrf=vrf, vid=vid),
            )
            if isinstance(nic, NIC):
                require(not nic.vrf_id or nic.vrf_id == vrf, "VRF de l'interface différente")
            obj = None
            if not isinstance(vrf, dict):
                obj = one(
                    IPAddress.objects.extra(
                        where=["host(address)=%s"], params=[str(addr.ip)]
                    ).filter(vrf_id=vrf)
                )
            if obj:
                p.match(k, obj)
                require(
                    obj.assigned_object_type_id == ct
                    and obj.assigned_object_id == value(nic)
                    and ip.ip_interface(str(obj.address)) == addr,
                    "adresse déjà présente, masque ou attribution incompatible",
                )
                ipid = obj.pk
            elif "ip" in p.only:
                ipid = p.write(
                    k,
                    IPAddress,
                    dict(
                        assigned_object_type_id=ct,
                        assigned_object_id=value(nic),
                        address=str(addr),
                        vrf_id=vrf,
                    ),
                )
            else:
                p.skip(k, "adresse à créer au préalable")
                continue
            assigned[gid, name].append((vrf, info.get("trunks")))
            if "primary" in p.only:
                for idx, rule in enumerate(p.options["priority"]):
                    if "interface" in rule and not fnmatchcase(name, rule["interface"]):
                        continue
                    if "prefix" in rule and addr.ip not in ip.ip_network(rule["prefix"]):
                        continue
                    if "vrf" in rule and routes.get(rule["vrf"], "unknown") != vrf:
                        continue
                    if "vid" in rule and rule["vid"] != vid:
                        continue
                    primary[gid, addr.version].append((idx, ipid))
                    break
        except ERRORS as e:
            denied.add((gid, name))
            p.guard(k, e)
    if {"vrfs", "ip"} <= p.only:
        for port, items in assigned.items():
            nic = p.nics[port]
            vrf = items[0][0]
            if (
                port in denied
                or port not in p.owned_nics
                or not vrf
                or any(t or v != vrf for v, t in items)
            ):
                continue
            if isinstance(nic, NIC) and nic.vrf_id:
                continue
            k = key("nic-vrf", *port)
            if k in p.old:
                p.skip(k, "VRF retirée manuellement")
                continue
            if (
                isinstance(nic, NIC)
                and IPAddress.objects.filter(assigned_object_type_id=ct, assigned_object_id=nic.pk)
                .exclude(vrf_id=vrf if type(vrf) is int else -1)
                .exists()
            ):
                p.skip(k, "autre VRF présente sur l'interface")
                continue
            p.changes.append(
                dict(
                    update="vminterface",
                    key=k,
                    id=value(nic),
                    before=dict(vrf_id=None),
                    values=dict(vrf_id=vrf),
                )
            )

            def bind(nic=value(nic), vrf=vrf):
                obj = NIC.objects.get(pk=p.resolve(nic))
                require(not obj.vrf_id, "VRF renseignée entre-temps")
                obj.snapshot()
                obj.vrf_id = p.resolve(vrf)
                obj.full_clean()
                obj.save()

            p.jobs.append((k, bind))
    for (gid, family), opts in primary.items():
        rank = min(x[0] for x in opts)
        best = [x[1] for x in opts if x[0] == rank]
        k = key("primary", gid, family)
        if len(best) != 1:
            p.conflicts.append(k + " priorité ex æquo")
            continue
        vm = p.vms[gid]
        field = f"primary_ip{family}_id"
        if getattr(vm, field, None):
            if getattr(vm, field) != best[0]:
                p.skip(k, "principale existante conservée")
            continue
        if (
            isinstance(vm, VM)
            and not p.payload["config"]["guests"].get(gid)
            and not vm.comments.count("pve-state:")
        ):
            p.skip(k, "VM manuelle")
            continue
        if k in p.old:
            p.skip(k, "adresse principale retirée manuellement")
            continue
        p.changes.append(
            dict(
                update="virtualmachine",
                key=k,
                id=value(vm),
                before={field: None},
                values={field: best[0]},
            )
        )

        def save(pk=value(vm), field=field, ipid=best[0]):
            obj = VM.objects.get(pk=p.resolve(pk))
            require(not getattr(obj, field), "adresse principale renseignée entre-temps")
            obj.snapshot()
            setattr(obj, field, p.resolve(ipid))
            obj.full_clean()
            obj.save()

        p.jobs.append((k, save))


def ipam(p):
    routes = routers(p)
    if not p.only & {"ip", "primary", "prefixes", "vlans"}:
        return
    rows, nets, ports, ips = infer(p, routes)
    if p.only & {"vlans", "prefixes"}:
        mapping = switches(p, rows)
        if "prefixes" in p.only:
            prefixes(p, mapping, nets)
        if "vlans" in p.only:
            attach(p, ports, mapping)
    if p.only & {"ip", "primary"}:
        addresses(p, ips, routes)
