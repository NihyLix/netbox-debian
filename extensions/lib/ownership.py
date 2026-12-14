"""État signé des valeurs créées par l'automate. Aucune appropriation par le nom."""

import re

from common import require
from django.core.signing import BadSignature, Signer

STATE = re.compile(r"<!-- pve-state:([a-zA-Z0-9_:.=-]+) -->")
SIGN = Signer(salt="netbox-integrations.ownership.v2")


def desired(g, config):
    fields = {"name": g["name"], **g.get("resources", {})}
    device = config.get("nodes", {}).get(g.get("node"))
    if device:
        fields["device_id"] = device
    return fields


def marker_state(g, fields, pk):
    return {
        "pk": pk,
        "vmid": g["id"],
        "identity": g.get("identity"),
        "node": g.get("node"),
        "fields": fields,
    }


def encode(state):
    return "<!-- pve-state:" + SIGN.sign_object(state) + " -->"


def owned_changes(vm, g, config, marker):
    matches = STATE.findall(vm.comments)
    if not matches:
        require("pve-state:" not in vm.comments, "Signature de propriété illisible")
        require(
            marker not in vm.comments
            or config.get("mode", "manual") == "manual"
            or config["guests"].get(g["id"]) == vm.pk,
            "Ancien marqueur, association explicite requise",
        )
        require(vm.name.casefold() == g["name"].casefold(), "Nom différent sur une VM non gérée")
        return {}, None
    require(len(matches) == 1 and marker in vm.comments, "Marqueur ambigu")
    try:
        old = SIGN.unsign_object(matches[0])
    except BadSignature:
        raise ValueError("Marqueur altéré") from None
    require(
        old["pk"] == vm.pk and old["vmid"] == g["id"] and old["identity"] == g.get("identity"),
        "Réutilisation possible du VMID ou changement de génération",
    )
    if not old["identity"]:
        require(not g.get("node"), "Génération d’invité non vérifiable")
        return {}, None
    values = desired(g, config)
    baseline = dict(old["fields"])
    changes = {}
    for field, last in old["fields"].items():
        current = getattr(vm, field)
        if current != last:
            if field in ("name", "device_id"):
                raise ValueError("Modification manuelle de l’identité")
            baseline.pop(field)
        elif field == "device_id" and field not in values:
            raise ValueError("Nœud de destination sans association")
        elif field in values and values[field] != last:
            baseline[field] = changes[field] = values[field]
    new = marker_state(g, baseline, vm.pk)
    if old == new:
        return {}, None
    return changes, STATE.sub(lambda _: encode(new), vm.comments)
