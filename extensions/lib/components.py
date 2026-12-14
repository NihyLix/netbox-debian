"""Réconciliation de composants sans migration de l'inventaire NetBox."""

import json
import os
import tempfile
from pathlib import Path

from common import (
    BASE,
    CURRENT,
    DATA,
    ETC,
    ROOT,
    Failure,
    atomic,
    canonical,
    digest,
    require,
    secure,
)


def parts(m, c, v):
    def hashfile(p):
        return m.digest_file(p) if p.is_file() else None

    def files(p):
        return {str(k): hashfile(k) for k in sorted(p.rglob("*")) if k.is_file()}

    d = c["discovery"]
    return {
        "core": digest([v, m.selected(c), m.desired_config(c), hashfile(m.core_lock(v))]),
        "venv": hashfile(ROOT / "locks/backend-py313.txt"),
        "api": digest(
            [hashfile(ROOT / "lib" / k) for k in ("backend.py", "pve_tls.py")]
            + [hashfile(ROOT / "systemd/netbox-integrations-api.service")]
        ),
        "pve": digest(
            [
                c.get(k)
                for k in (
                    "operator",
                    "pve_host",
                    "pve_user",
                    "pve_token_name",
                    "pve_tls",
                    "pve_ca_sha256",
                )
            ]
            + [hashfile(Path(c["pve_secret_file"])) if c["proxbox"] else None]
        ),
        "tls": digest(
            [
                files(ETC / "certificates"),
                hashfile(Path(c["trust_file"])),
                c["netbox_host"],
                c["bridge_subnet"],
            ]
        ),
        "orb": digest(
            [
                d,
                hashfile(Path(d["credentials_file"])) if d["snmp"] or d["ssh"] else None,
                hashfile(Path(d["known_hosts_file"])) if d["ssh"] else None,
            ]
        ),
        "diode": digest(
            [hashfile(ROOT / "locks" / n) for n in ("diode.json", "images.json")]
            + [hashfile(ROOT / "lib/render.py"), hashfile(ROOT / "templates/bootstrap-clients.sh")]
        ),
        "images": hashfile(ROOT / "locks/images.json"),
    }


def plan(m, c, old, now):
    if old["version"] != m.read_version() or old["modules"] != m.selected(c):
        return None
    previous = old.get("parts")
    if previous:
        if previous.get("core") != now["core"] or previous.get("images") != now["images"]:
            return None
        changes = {k for k in now if previous.get(k) != now[k]}
    else:
        # Migration historique. Revalider les versions et les verrous indépendamment
        # de la signature globale de la première génération.
        m.verify_pins(CURRENT / "venv", CURRENT / "integrations.lock")
        if (CURRENT / "integrations.lock").read_text() != m.filtered_lock(c, old["version"], False):
            return None
        changes = {"api", "pve", "diode", "orb", "tls"}
    for f, h in old["files"].items():
        path = Path(f)
        if path.is_file() and m.digest_file(path) == h:
            continue
        if path in [BASE / k for k in m.MANAGED]:
            return None
        if path.name == "agent.yaml":
            changes.add("orb")
        elif path.name == "compose.json":
            changes.add("diode")
        elif path.name.startswith("netbox-integrations-api."):
            changes.add("api")
        elif path in [dst for dst, _ in m.units()]:
            changes.add("units")
        else:
            changes.add("tls")
    if c["proxbox"]:
        try:
            m.user(
                "netbox", m.APP / "api/bin/python", "-EsB", ROOT / "lib/backend.py", "--verify-sdk"
            )
        except (Failure, OSError):
            changes.add("venv")
    return changes


def paths(m):
    return [
        ETC / "installed.json",
        ETC / "fast.approved",
        ETC / "pve-token.sha256",
        ETC / "pending-approval",
        ETC / "targets.review.json",
        ETC / "service.key",
        ETC / "tls",
        BASE / "integrations-trust.pem",
        BASE / "integrations-diode.json",
        DATA / "backend",
        m.STACK,
        *[p for p, _ in m.units()],
    ]


def checkpoint(m, old, services):
    parent = m.BACKUPS / "components"
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder = Path(tempfile.mkdtemp(dir=parent, prefix="config-"))
    rec = {
        "state": "components",
        "file": str(folder / "files.tar"),
        "services": services,
        "api": str((m.APP / "api").resolve()) if (m.APP / "api").is_symlink() else None,
        "code": old.get("code"),
        "present": [str(p) for p in paths(m) if p.exists()],
    }
    m.execute(
        "tar",
        "-C",
        "/",
        "--exclude=var/lib/netbox-integrations/stack/pgdata",
        "--exclude=var/lib/netbox-integrations/stack/redisdata",
        "--exclude=var/lib/netbox-integrations/backend/state",
        "-cf",
        rec["file"],
        *[s[1:] for s in rec["present"]],
    )
    rec["sha"] = m.digest_file(rec["file"])
    atomic(m.TX, canonical(rec))
    return rec


def rollback(m, rec):
    f = Path(rec["file"])
    require(
        f.parent.parent == m.BACKUPS / "components" and m.digest_file(f) == rec["sha"],
        "Archive de configuration invalide",
    )
    for svc in reversed(rec["services"]):
        m.ctl("stop", svc)
    if rec.get("sqlite"):
        state = DATA / "backend/state"
        require(
            m.digest_file(f.parent / "state.tar") == rec["sqlite"], "Sauvegarde SQLite divergente"
        )
        if state.exists():
            state.rename(state.with_name("state.failed-" + os.urandom(6).hex()))
        m.execute("tar", "-C", state.parent, "-xf", f.parent / "state.tar")
    for p in paths(m):
        if str(p) not in rec["present"] and p.is_file():
            p.unlink()
    m.execute("tar", "-C", "/", "--numeric-owner", "-xf", f)
    if rec["api"]:
        m.write_link(m.APP / "api", rec["api"])
    if rec["code"]:
        m.write_link(m.APP / "current", rec["code"])
    m.ctl("daemon-reload")
    for svc in rec["services"]:
        m.ctl("start", svc)
    m.TX.unlink()
    m.log("Ancienne configuration restaurée, aucune substitution PostgreSQL")


def reconcile(m, c, old, now, changes, renew=()):
    from render import material, render

    m.log(
        "Mise à jour ciblée : " + ", ".join(sorted(changes))
        if changes
        else "Mise à jour du gestionnaire seul"
    )
    api = c["proxbox"] and bool(changes & {"api", "venv", "tls", "units"})
    diode = c["discovery_enabled"] and bool(changes & {"diode", "tls", "units"})
    gateway = bool(changes & {"tls", "units"})
    orb = c["discovery_enabled"] and ("orb" in changes or diode)
    if orb:
        m.ensure_idle()
    if "venv" in changes and c["proxbox"]:
        candidate = m.APP / ("venv-" + os.urandom(5).hex())
        m.env_build(candidate, ROOT / "locks/backend-py313.txt")
        m.user("netbox", candidate / "bin/python", "-EsB", ROOT / "lib/backend.py", "--verify-sdk")
    services = [
        m.PREFIX + s for s, on in (("gateway", gateway), ("api", api), ("diode", diode)) if on
    ]
    rec = checkpoint(m, old, services)
    if api and "venv" in changes:
        m.ctl("stop", m.PREFIX + "api")
        backup = Path(rec["file"]).parent / "state.tar"
        m.execute("tar", "-C", DATA / "backend", "-cf", backup, "state")
        rec["sqlite"] = m.digest_file(backup)
        atomic(m.TX, canonical(rec))
        m.write_link(m.APP / "api", candidate)
    for name in renew:
        (ETC / "tls" / name).rename(Path(rec["file"]).parent / ("expired-" + name))
    s = material(c) if gateway else json.loads(secure(ETC / "secrets.json"))
    if orb:
        m.diode_sources()
        render(c, s)
        m.execute(*m.COMPOSE, "--profile", "discovery", "config", "--quiet")
    m.set_units(c)
    for unit in services:
        m.ctl("restart", unit)
    for unit in m.installed_services():
        if not m.active(unit):
            m.ctl("start", unit)
    m.wait_for("services locaux", lambda: m.local_health(c) is None, 240)
    permitted = True
    if c["proxbox"] and ("pve" in changes or not (ETC / "fast.approved").exists()):
        permitted = m.ep.provision(c, s)
    if permitted:
        m.health(c)
    old.update(
        signature=m.content_id(c, old["version"]),
        parts=now,
        files=m.generated_files(c),
        code=str(ROOT),
    )
    atomic(ETC / "installed.json", canonical(old))
    m.TX.unlink()
    return 0 if permitted else 3
