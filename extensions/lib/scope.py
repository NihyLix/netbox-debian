"""Sélection locale déterministe. Une liste vide ne signifie jamais tout le cluster."""

import ipaddress
import re

from common import require

DEFAULTS = {
    "enabled": False,
    "mode": "manual",
    "every_minutes": 5,
    "ids": [],
    "ranges": [],
    "exclude_ids": [],
    "exclude_ranges": [],
    "exclude_tags": [],
}


def ranges(values):
    out = []
    for val in values:
        require(
            isinstance(val, str) and re.fullmatch(r"[1-9]\d{0,8}-[1-9]\d{0,8}", val),
            "Plage VMID attendue A-B",
        )
        a, b = map(int, val.split("-"))
        require(a <= b, "Plage VMID inversée")
        out.append((a, b))
    return out


def configure(c):
    c.setdefault("adaptive_patches", True)
    c.setdefault("sdn", False)
    require(
        type(c["adaptive_patches"]) is bool and type(c["sdn"]) is bool,
        "Booléens adaptive_patches et sdn requis",
    )
    c.setdefault("guests", {})
    c.setdefault("nodes", {})
    c.setdefault("vrfs", {})
    c.setdefault("netbox_cluster_id", 0)
    c.setdefault("expected_nodes", 0)
    c.setdefault("cluster_name", "")
    c.setdefault("pve_tls", "strict")
    require(c["pve_tls"] in ("strict", "legacy-ca"), "Mode TLS PVE incorrect")
    s = c.setdefault("sync", {})
    require(not set(s) - set(DEFAULTS), "Option sync inconnue")
    if s.get("enabled"):
        s.setdefault("mode", "all")
    s = c["sync"] = DEFAULTS | s
    require(
        type(s["enabled"]) is bool and (not s["enabled"] or c["proxbox"]),
        "Automatisation PVE invalide",
    )
    require(
        s["mode"] in ("all", "ranges", "list", "manual")
        and not (s["enabled"] and s["mode"] == "manual"),
        "Sélection ou mode manuel incompatible",
    )
    require(
        type(s["every_minutes"]) is int and 1 <= s["every_minutes"] <= 1440,
        "Intervalle hors limites",
    )
    for option in ("ids", "ranges", "exclude_ids", "exclude_ranges", "exclude_tags"):
        require(isinstance(s[option], list), "Liste de sélection attendue")
    require(
        all(type(i) is int and 0 < i < 10**9 for i in s["ids"] + s["exclude_ids"]), "VMID invalide"
    )
    require(
        all(
            isinstance(t, str) and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.+-]*", t)
            for t in s["exclude_tags"]
        ),
        "Tag invalide",
    )
    ranges(s["ranges"] + s["exclude_ranges"])
    require(
        (s["mode"] != "ranges" or s["ranges"]) and (s["mode"] != "list" or s["ids"]),
        "Sélection vide",
    )
    require(
        all(type(i) is int and i > 0 for i in c["nodes"].values())
        and len(set(c["nodes"].values())) == len(c["nodes"]),
        "ID équipements de nœuds invalides",
    )
    t = c.setdefault("timers", {})
    defaults = {
        "health_minutes": 60,
        "maintenance": "*-*-* 01:45:00 Europe/Paris",
        "update": "Sun *-*-* 03:15:00 Europe/Paris",
        "renew_days": 0,
    }
    require(not set(t) - set(defaults), "Option timers inconnue")
    t = c["timers"] = defaults | t
    require(
        type(t["health_minutes"]) is int
        and 5 <= t["health_minutes"] <= 1440
        and type(t["renew_days"]) is int
        and (t["renew_days"] == 0 or 15 <= t["renew_days"] <= 90),
        "Fréquence ou renouvellement incorrect",
    )
    for k in ("maintenance", "update"):
        require(re.fullmatch(r"[A-Za-z0-9 :*,./+~-]{1,96}", t[k]), "Calendrier systemd invalide")
    return c


def selected(c, vmid, tags=""):
    s = c["sync"]
    i = int(vmid)

    def inside(items):
        return any(a <= i <= b for a, b in ranges(items))

    if (
        i in s["exclude_ids"]
        or inside(s["exclude_ranges"])
        or set(re.split("[,; ]+", tags or "")) & set(s["exclude_tags"])
    ):
        return False
    return {
        "all": True,
        "manual": str(i) in c["guests"],
        "list": i in s["ids"],
        "ranges": inside(s["ranges"]),
    }[s["mode"]]


def targets(p, mode):
    allowed = [ipaddress.IPv4Network(item) for item in p["allowed"]]
    exclude = [ipaddress.IPv4Network(item) for item in p.get("exclude", [])]
    out = []
    for target in p[mode]:
        net = ipaddress.IPv4Network(target)
        require(any(net.subnet_of(n) for n in allowed), "Cible hors périmètre de découverte")
        require(mode == "ip" or "/" not in target, "SNMP et SSH exigent des hôtes")
        require(net.num_addresses <= 4096, "Périmètre de découverte trop grand")
        parts = [net]
        for x in exclude:
            parts = [
                q
                for n in parts
                for q in ([] if n.subnet_of(x) else n.address_exclude(x) if x.subnet_of(n) else [n])
            ]
        out.extend(parts)
    nets = list(ipaddress.collapse_addresses(out)) if mode == "ip" else sorted(set(out))
    return [str(n) if mode == "ip" else str(n.network_address) for n in nets]


def schedule(p, mode):
    minutes = p.get(mode + "_minutes", 0)
    require(
        type(minutes) is int
        and minutes
        in (0, 1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30, 60, 120, 180, 240, 360, 480, 720, 1440),
        "Fréquence Orb invalide",
    )
    if not minutes:
        return {}
    if minutes == 1440:
        return {"schedule": "0 0 * * *"}
    return {"schedule": f"*/{minutes} * * * *" if minutes < 60 else f"0 */{minutes // 60} * * *"}
