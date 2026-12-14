"""Rendu déterministe de surcharges systemd, sans exécuter de texte du site."""

import json
import time
from pathlib import Path

from common import DATA, ETC, atomic, canonical, require, secure


def overrides(c=None, base=Path("/etc/systemd/system")):
    t = c["timers"] if c else dict(health_minutes=60, maintenance="", update="")
    every = c["sync"]["every_minutes"] if c else 5
    if c and (ETC / "sync.approved").exists() and secure(ETC / "sync.approved").startswith("{"):
        every = 1
    schedules = {
        "netbox-integrations-health": f"OnUnitActiveSec=\nOnBootSec=10min\nOnUnitActiveSec={t['health_minutes']}min",
        "netbox-integrations-sync": f"OnActiveSec=\nOnUnitInactiveSec=\nOnActiveSec={every}min\nOnUnitInactiveSec={every}min",
        **{
            "netbox-managed-" + k: "OnCalendar=\nOnCalendar=" + t[k]
            for k in ("maintenance", "update")
        },
    }
    return {
        base / (name + ".timer.d/65-integrations.conf"): "[Timer]\n" + values + "\n"
        for name, values in schedules.items()
    }


def apply(m, c, remove=False):
    changed = []
    for path, body in overrides(c, m.UNITS).items():
        if remove:
            if path.exists():
                path.unlink()
                changed.append(path.parent.name[:-2])
        else:
            path.parent.mkdir(mode=0o755, exist_ok=True)
            if atomic(path, body, 0o644):
                changed.append(path.parent.name[:-2])
    if changed:
        m.ctl("daemon-reload")
        for unit in changed:
            if m.active(unit) and (not remove or unit.startswith("netbox-managed")):
                m.ctl("restart", unit)
    unit = "netbox-integrations-sync.timer"
    if remove or not c["sync"]["enabled"]:
        if m.active(unit) or (m.UNITS / "timers.target.wants" / unit).is_symlink():
            m.ctl("disable", "--now", unit)
        (ETC / "sync.approved").unlink(missing_ok=True)
    elif (ETC / "sync.approved").exists() and not m.active(unit):
        m.ctl("enable", "--now", unit)


def authorize(m, c, policy):
    require(c["proxbox"] and c["sync"]["enabled"], "Activer sync.enabled avant autorisation")
    saved = json.loads(secure(DATA / "preview.json"))
    require(
        saved["policy"] == policy and 0 <= time.time() - saved["time"] <= 900,
        "Revue de politique périmée ou inconnue",
    )
    source = {}
    m.ep.health(c, json.loads(secure(ETC / "secrets.json")), source)
    _, current = m.ep.inventory_policy(c, source["cluster"])
    require(current == policy, "Le périmètre a changé")
    atomic(ETC / "sync.approved", policy)
    apply(m, c)
    m.log("Autorisation enregistrée. Prochain import via netbox-integrations-sync.timer.")


def record(result):
    path = DATA / "sync-status.json"
    previous = json.loads(secure(path)) if path.exists() else {}
    ok = not result["conflicts"] and not result["missing"]
    stats = {
        "time": int(time.time()),
        "last_success": int(time.time()) if ok else previous.get("last_success"),
        "detected": result["detected"],
        "eligible": result["eligible"],
        "inventoried": len(result["inventoried"]),
        "created": sum("create" in op for op in result["changes"]),
        "updated": sum("update" in op for op in result["changes"]),
        "conflicts": len(result["conflicts"]),
        "missing": len(result["missing"]),
    }
    atomic(path, canonical(stats))
    return stats
