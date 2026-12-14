"""DCIM natif. Liaisons logiques et câbles physiques sont deux opérations distinctes."""

from common import require
from dcim.models import (
    Cable,
    Device,
    DeviceRole,
    DeviceType,
    Interface,
    MACAddress,
    Site,
)
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from guests import MAC
from planner import ERRORS, key, one, value
from probes import edges


def find_device(p, r, data):
    name = r["key"]
    k = key("device", name)
    p.observe(
        k,
        "devices",
        data["source"],
        dict(serial=r["serial"], name=r["name"], site=r["site"], model=data.get("model")),
    )
    obj = one(
        Device.objects.filter(
            Q(serial__iexact=r["serial"]) | Q(name__iexact=r["name"]) | Q(pk=r.get("id"))
        )
    )
    if obj:
        require(
            obj.serial == r["serial"]
            and obj.site_id == r["site"]
            and obj.name == r["name"]
            and obj.pk == r.get("id", obj.pk)
            and obj.device_type_id == r.get("model", obj.device_type_id),
            "série, site, ID, nom ou modèle divergent",
        )
        return p.match(k, obj)
    require(not r.get("id"), "équipement associé absent")
    if "devices" not in p.only:
        p.skip(k, "équipement à créer")
        return
    model = DeviceType.objects.get(pk=r["model"])
    require(not data.get("model") or data["model"] == model.model, "modèle source différent")
    ref = p.write(
        k,
        Device,
        dict(
            site_id=Site.objects.get(pk=r["site"]).pk,
            role_id=DeviceRole.objects.get(pk=r["role"]).pk,
            device_type_id=model.pk,
            name=r["name"],
            serial=r["serial"],
        ),
    )
    if model.interfacetemplates.exists():
        p.skip(k, "interfaces générées par le modèle, confirmer leurs ID au cycle suivant")
        return
    return ref


def ports(p, r, d, parent):
    device = r["key"]
    ct = ContentType.objects.get_for_model(Interface).pk

    def kind(name):
        return r.get("ports", {}).get(name, d["ports"][name].get("type"))

    for name in sorted(d["ports"], key=lambda n: (kind(n) != "lag", n)):
        x = d["ports"][name]
        k = key("port", device, name)
        try:
            t = kind(name)
            mac = x.get("mac", "").upper()
            p.observe(k, "devices", d["source"], x)
            expected = r.get("bindings", {}).get(name)
            obj = (
                one(Interface.objects.filter(device_id=parent.pk, name__iexact=name))
                if isinstance(parent, Device)
                else None
            )
            if mac:
                require(MAC.fullmatch(mac), "MAC illisible")
            owner = one(MACAddress.objects.filter(mac_address=mac)) if mac else None
            if obj:
                same = (
                    owner
                    and owner.assigned_object_type_id == ct
                    and owner.assigned_object_id == obj.pk
                )
                managed = p.owned(k, obj)
                require(not owner or same, "MAC attachée ailleurs")
                require(not mac or same or not obj.mac_addresses.exists(), "MAC du port différente")
                require(
                    (not expected or obj.pk == expected) and (expected or managed or same),
                    "lier explicitement l'ID du port",
                )
                require(not t or t == obj.type, "type de port contradictoire")
                require(
                    not x.get("lag") or obj.lag_id and obj.lag.name == x["lag"],
                    "agrégation différente",
                )
                p.ports[device, name] = p.match(k, obj)
                if managed:
                    p.owned_ports.add((device, name))
                    if "devices" in p.only:
                        fields = {}
                        for f in ("speed", "mtu"):
                            if x.get(f) and f in p.old[k].get("last", {}):
                                if getattr(obj, f) == p.old[k]["last"][f]:
                                    fields[f] = x[f]
                                else:
                                    p.skip(k, f + " manuel conservé")
                        p.write(k, Interface, fields, obj)
                continue
            require(not expected and not owner, "ID lié absent ou MAC déjà affectée")
            if "devices" not in p.only or not t:
                p.skip(k, "port absent ou type non vérifié")
                continue
            require(not x.get("type") or x["type"] == t, "type déclaré divergent")
            fields = dict(device_id=value(parent), name=name, type=t)
            fields.update({f: x[f] for f in ("speed", "mtu") if x.get(f) and x[f] > 0})
            if "is_enabled" in x:
                fields["enabled"] = x["is_enabled"]
            if x.get("lag"):
                lag = p.ports.get((device, x["lag"]))
                require(
                    lag and kind(x["lag"]) == "lag" and t != "lag", "LAG introuvable ou invalide"
                )
                fields["lag_id"] = value(lag)
            ref = p.write(k, Interface, fields)
            p.ports[device, name] = ref
            p.owned_ports.add((device, name))
            if mac:
                p.write(
                    key("mac", mac),
                    MACAddress,
                    dict(mac_address=mac, assigned_object_type_id=ct, assigned_object_id=ref),
                )
        except ERRORS as e:
            p.guard(k, e)


def physical(p):
    cfg = {r["key"]: r for r in p.options["device"]}
    for d in p.sources.get("devices", []):
        k = d["key"]
        try:
            parent = find_device(p, cfg[k], d)
            if parent:
                ports(p, cfg[k], d, parent)
        except ERRORS as e:
            p.guard(k, e)
    if not p.only & {"topology", "cables"}:
        return
    offline = {
        (d["key"], iface)
        for d in p.sources.get("devices", [])
        for iface, v in d["ports"].items()
        if v.get("is_up") is False or v.get("is_enabled") is False
    }
    for edge in edges(p.sources.get("neighbors", [])):
        a, b = tuple(edge["a"]), tuple(edge["b"])
        label = key("link", *a, *b)
        x, y = p.ports.get(a), p.ports.get(b)
        level = edge["confidence"]
        if not (isinstance(x, Interface) and isinstance(y, Interface)) and level != "conflictuel":
            level = "incertain"
        if level == "confirmé":
            if (
                a in offline
                or b in offline
                or any(
                    not obj.enabled
                    or not obj.is_wired
                    or obj.is_lag
                    or obj.is_virtual
                    or obj.is_bridge
                    or obj.parent_id
                    or obj.type == "other"
                    for obj in (x, y)
                )
            ):
                level = "incertain"
            elif x.cable_id and x.cable_id == y.cable_id:
                p.match(label, x.cable)
            elif any(obj.cable_id or obj.mark_connected for obj in (x, y)):
                level = "conflictuel"
            elif p.old.get(label, {}).get("last_applied"):
                level = "conflictuel"
            elif "cables" in p.only:
                p.changes.append(dict(create="dcim.Cable", key=label, values=dict(a=x.pk, b=y.pk)))

                def save(x=x, y=y):
                    cable = Cable(a_terminations=[x], b_terminations=[y])
                    cable.full_clean()
                    cable.save()

                p.jobs.append((label, save))
            else:
                p.skip(label, "câble possible, politique distincte")
        edge["confidence"] = level
        p.observe(
            label, "topology" if "topology" in p.only else "cables", edge["protocols"], edge, level
        )
        if level == "conflictuel":
            p.conflicts.append(label + " voisin contradictoire ou port occupé")
        if level in ("incertain", "probable"):
            p.skip(label, "preuve physique insuffisante")
