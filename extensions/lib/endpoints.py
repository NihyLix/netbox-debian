import grp
import ipaddress
import json
import os
import subprocess
import time
import urllib.parse
from contextlib import contextmanager

import pve_tls
from common import (
    BASE,
    CURRENT,
    DATA,
    ETC,
    ROOT,
    Failure,
    address,
    atomic,
    bearer,
    canonical,
    digest,
    request,
    require,
    secure,
)
from guests import check_pve, collect, pve_call, resource_ids

API = "https://localhost:18800"
TRUST = BASE / "integrations-trust.pem"


def worker(cmd, data=None):
    env = ["PYTHONDONTWRITEBYTECODE=1", f"REQUESTS_CA_BUNDLE={TRUST}", f"SSL_CERT_FILE={TRUST}"]
    release = os.environ.get("NB_RELEASE", str(CURRENT))
    args = [
        "runuser",
        "-u",
        "netbox",
        "--",
        "env",
        *env,
        f"NB_RELEASE={release}",
        release + "/venv/bin/python",
        str(ROOT / "lib/django_ops.py"),
        cmd,
    ]
    proc = subprocess.run(
        args, input=canonical(data or {}), capture_output=True, text=True, timeout=600
    )
    if proc.returncode:
        last = proc.stderr.strip().splitlines()
        msg = (
            last[-1]
            if last
            and last[-1].startswith(
                (
                    "Opération Django refusée (",
                    "Publication contrôlée du modèle",
                    "Politique de synchronisation modifiée",
                    "Autorité FastAPI non confirmée",
                    "Compte ou jeton inattendu",
                    "Plan périmé",
                )
            )
            else "Échec du contrôle, vérifier les droits et la configuration"
        )
        raise Failure(f"{cmd} (Django) : {msg}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


@contextmanager
def admin(c):
    obj = worker("issue", {"operator": c["operator"]})
    try:
        yield {"Authorization": obj["auth"]}
    finally:
        worker("revoke", {"operator": c["operator"], "id": obj["id"]})


def nb(c, path, headers, method="GET", body=None):
    return request(f"https://localhost:19443/api/{path}", method, body, headers, TRUST, timeout=90)


def backend(s, path, method="GET", body=None):
    return request(API + path, method, body, {"X-Proxbox-API-Key": s["backend_key"]}, TRUST)


def rows(c, kind, h):
    v = nb(c, f"plugins/proxbox/endpoints/{kind}/?limit=2", h)
    require(
        not v["next"] and v["count"] <= 1, "Plusieurs endpoints existent, aucune adoption implicite"
    )
    return v["results"]


def target(c, kind, name, h):
    try:
        ip = ipaddress.IPv4Address(name)
    except ValueError:
        return {"domain": name}
    # Le champ domain de Proxbox refuse certains littéraux. Réutiliser un objet IPAM existant non ambigu.
    data = nb(
        c, "ipam/ip-addresses/?" + urllib.parse.urlencode({"address": str(ip), "limit": 2}), h
    )
    require(
        data["count"] == 1 and ipaddress.ip_interface(data["results"][0]["address"]).ip == ip,
        f"{kind} : objet IPAM de gestion unique requis pour {ip}",
    )
    return {"ip_address": data["results"][0]["id"]}


def normalized(k, v):
    if isinstance(v, dict):
        return v.get("id") if k == "ip_address" else v.get("value")
    return v


def ensure(c, kind, payload, h):
    result = rows(c, kind, h)
    base = f"plugins/proxbox/endpoints/{kind}/"
    secrets = {"token_secret", "token_value", "token"}
    if not result:
        return nb(c, base, h, "POST", payload)["id"]
    row = result[0]
    require(row["name"] == payload["name"], f"Endpoint {kind} préexistant hors gestion")
    require(
        all(normalized(k, row.get(k)) == v for k, v in payload.items() if k not in secrets),
        f"Endpoint {kind} divergent, révision explicite requise",
    )
    return row["id"]


def auth_path(kind, pk):
    return f"plugins/proxbox/endpoints/{kind}/{int(pk)}/connection-authority/"


def local_fast():
    return {
        "domain": "localhost",
        "port": 18800,
        "use_websocket": False,
        "server_side_websocket": False,
        "use_https": True,
        "verify_ssl": True,
        "enabled": True,
        "name": "inventory-fastapi",
    }


def review(c, s, h):
    fast = local_fast()
    fp = worker("fingerprint", fast)["fingerprint"]
    out = {
        "fastapi": {
            "target": fast,
            "target_fingerprint": fp,
            "approved": (ETC / "fast.approved").is_file()
            and (ETC / "fast.approved").read_text() == fp,
        }
    }
    for kind in ("netbox", "proxmox"):
        data = rows(c, kind, h)
        require(
            len(data) == 1 and data[0]["name"] == "inventory-" + kind,
            f"Endpoint {kind} géré absent",
        )
        out[kind] = nb(c, auth_path(kind, data[0]["id"]), h)
        out[kind]["id"] = data[0]["id"]
        t = out[kind]["target"]
        expected = "localhost" if kind == "netbox" else c["pve_host"]
        require(
            (t["domain"] or t["ip_address"]) == expected
            and t["port"] == (19443 if kind == "netbox" else 8006)
            and t["verify_ssl"]
            and (not t["ip_address"] or t["ip_address"] == address(expected)),
            f"Cible {kind} différente du site",
        )
        if kind == "proxmox":
            require(
                t["username"] == c["pve_user"]
                and t["token_name"] == c["pve_token_name"]
                and data[0]["allow_writes"] is False,
                "Identité ou permissions de la cible PVE divergentes",
            )
        else:
            require(
                t["token_version"] == "v2"
                and t["token_identity"] == (ETC / "service.key").read_text(),
                "Identité du jeton NetBox divergente",
            )
    return out


def configure(c, s, h):
    ids = worker(
        "account", {"token": s["service_token"], "reactivate": (ETC / "disabled").exists()}
    )
    atomic(ETC / "service.key", ids["key"])
    worker("settings", {"ips": [address(c["pve_host"]), "127.0.0.1"]})
    ensure(
        c,
        "netbox",
        dict(
            name="inventory-netbox",
            domain="localhost",
            port=19443,
            verify_ssl=True,
            token_version="v2",
            token_key=ids["key"],
            token_secret=s["service_token"],
        ),
        h,
    )
    ensure(
        c,
        "proxmox",
        dict(
            name="inventory-proxmox",
            **target(c, "proxmox", c["pve_host"], h),
            port=8006,
            verify_ssl=True,
            username=c["pve_user"],
            token_name=c["pve_token_name"],
            token_value=secure(c["pve_secret_file"]),
            mode="cluster",
            enabled=True,
            allow_writes=False,
        ),
        h,
    )
    return review(c, s, h)


def provision(c, s):
    atomic(ETC / "pending-approval", "1")
    with admin(c) as h:
        state = configure(c, s, h)
        # Chaque empreinte inclut la cible effective. L'opérateur reçoit un document sans secret.
        doc = {
            "operator": c["operator"],
            "site": c["netbox_host"],
            "targets": {
                k: {"target": v["target"], "fingerprint": v["target_fingerprint"]}
                for k, v in state.items()
            },
        }
        doc["targets"]["proxmox"]["resolved_ipv4"] = address(c["pve_host"])
        rule = pve_tls.policy(c)
        if rule:
            doc["targets"]["proxmox"]["ca_sha256"] = rule["sha256"]
            rule["ipv4"] = doc["targets"]["proxmox"]["resolved_ipv4"]
        candidate = ETC / "targets.review.json"
        approved = ETC / "targets.approved.json"
        atomic(candidate, json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
        if not approved.exists() or json.loads(secure(approved)) != doc:
            print("APPROBATION REQUISE — comparer les cibles de", candidate, flush=True)
            return False
        # Seule une approbation correspondant exactement à la politique autorise le SDK.
        rule_file = DATA / "backend/legacy.json"
        if rule or rule_file.exists():
            atomic(rule_file, canonical(rule), 0o640, grp.getgrnam("proxbox-inventory").gr_gid)
        # Une rotation de la valeur seule ne change pas l'identité de la cible.
        marker = ETC / "pve-token.sha256"
        token = secure(c["pve_secret_file"])
        if marker.is_file() and secure(marker) != digest(token):
            nb(
                c,
                f"plugins/proxbox/endpoints/proxmox/{state['proxmox']['id']}/",
                h,
                "PATCH",
                {"token_value": token},
            )
            state = review(c, s, h)
            require(
                all(
                    v["target_fingerprint"] == doc["targets"][k]["fingerprint"]
                    for k, v in state.items()
                ),
                "Cible modifiée pendant la rotation",
            )
        for kind in ("fastapi", "netbox", "proxmox"):
            r = state[kind]
            if kind == "fastapi":
                if backend(s, "/auth/bootstrap-status")["needs_bootstrap"]:
                    backend(
                        s,
                        "/auth/register-key",
                        "POST",
                        {"api_key": s["backend_key"], "label": "inventory"},
                    )
                backend(s, "/auth/keys")
                existing_nb = backend(s, "/netbox/endpoint")
                existing_px = backend(s, "/proxmox/endpoints")
                require(
                    len(existing_nb) <= 1
                    and all(
                        row["name"] == "inventory-netbox"
                        and row["domain"] == "localhost"
                        and row["port"] == 19443
                        and row["verify_ssl"]
                        for row in existing_nb
                    ),
                    "Endpoint NetBox inconnu dans le backend",
                )
                name = f"inventory-proxmox (nb:{state['proxmox']['id']})"
                require(
                    len(existing_px) <= 1
                    and all(
                        row["name"] == name
                        and row["verify_ssl"]
                        and not row["allow_writes"]
                        and (row.get("domain") or row["ip_address"]) == c["pve_host"]
                        and row["port"] == 8006
                        for row in existing_px
                    ),
                    "Endpoint PVE orphelin ou divergent dans le backend",
                )
                pk = ensure(c, kind, dict(**local_fast(), token=s["backend_key"]), h)
                require(
                    worker("inspect")["fastapi"] == r["target_fingerprint"],
                    "Empreinte FastAPI enregistrée divergente",
                )
                atomic(ETC / "fast.approved", r["target_fingerprint"])
            elif not r["approved"]:
                reply = nb(
                    c,
                    auth_path(kind, r["id"]),
                    h,
                    "PUT",
                    {"target_fingerprint": r["target_fingerprint"]},
                )
                require(
                    reply["approved"] and reply["target_fingerprint"] == r["target_fingerprint"],
                    "Approbation refusée",
                )
        current = review(c, s, h)
        require(
            all(
                v["approved"] and v["target_fingerprint"] == state[k]["target_fingerprint"]
                for k, v in current.items()
            ),
            "Cible modifiée pendant la revue",
        )
        worker(
            "push",
            {
                "fast": pk,
                "key": s["backend_key"],
                "netbox": state["netbox"]["id"],
                "proxmox": state["proxmox"]["id"],
            },
        )
    require(
        len(backend(s, "/netbox/endpoint")) == 1 and len(backend(s, "/proxmox/endpoints")) == 1,
        "Enregistrement incomplet ou doublon côté backend",
    )
    atomic(marker, digest(token))
    (ETC / "pending-approval").unlink(missing_ok=True)
    return True


def service(c, s):
    return bearer("nbt_" + (ETC / "service.key").read_text() + "." + s["service_token"])


class MissingRegistration(Failure):
    """Liste authentifiée vide après attestation des destinations du plugin."""


def health(c, s, inventory_source=None):
    approved = json.loads(secure(ETC / "targets.approved.json"))
    require(
        approved["targets"]["proxmox"]["resolved_ipv4"] == address(c["pve_host"]),
        "Adresse de gestion PVE modifiée",
    )
    require(
        approved["operator"] == c["operator"] and approved["site"] == c["netbox_host"],
        "Approbation attachée à un autre site",
    )
    require(
        secure(ETC / "pve-token.sha256") == digest(secure(c["pve_secret_file"])),
        "Jeton Proxmox modifié",
    )
    rule = pve_tls.policy(c)
    require(
        approved["targets"]["proxmox"].get("ca_sha256") == (rule["sha256"] if rule else None),
        "Politique CA différente de l’approbation",
    )
    rule_file = DATA / "backend/legacy.json"
    if rule:
        rule["ipv4"] = approved["targets"]["proxmox"]["resolved_ipv4"]
    require(
        (json.loads(rule_file.read_text()) if rule_file.exists() else None) == rule,
        "Politique SDK divergente",
    )
    h = service(c, s)
    require(
        nb(c, "plugins/proxbox/settings/runtime/", h)["ensure_netbox_objects"] is False,
        "Paramètres de démarrage Proxbox divergents",
    )
    nb(c, "virtualization/virtual-machines/?limit=1", h)
    state = review(c, s, h)
    require(
        all(
            x["approved"]
            and x["target"] == approved["targets"][k]["target"]
            and x["target_fingerprint"] == approved["targets"][k]["fingerprint"]
            for k, x in state.items()
        ),
        "Approbation administrateur attendue",
    )
    ensure_fast = rows(c, "fastapi", h)
    require(
        worker("inspect")["fastapi"] == state["fastapi"]["target_fingerprint"],
        "Attestation FastAPI différente de la cible attendue",
    )
    require(
        ensure_fast and all(ensure_fast[0].get(k) == v for k, v in local_fast().items()),
        "Endpoint FastAPI divergent",
    )
    back = backend(s, "/netbox/endpoint")
    if back == []:
        raise MissingRegistration("Destination NetBox absente du backend, exécuter configure")
    require(
        len(back) == 1
        and back[0]["token_version"] == "v2"
        and back[0]["verify_ssl"]
        and back[0]["domain"] == "localhost"
        and back[0]["port"] == 19443
        and back[0]["name"] == "inventory-netbox",
        "Endpoint NetBox absent de SQLite ou divergent",
    )
    require(
        backend(s, f"/netbox/endpoint/{back[0]['id']}/probe")["status"] == "reachable",
        "Échec de la sonde authentifiée du backend",
    )
    px = backend(s, "/proxmox/endpoints")
    if px == []:
        raise MissingRegistration("Destination PVE absente du backend, exécuter configure")
    require(
        len(px) == 1
        and (px[0].get("domain") or px[0]["ip_address"]) == c["pve_host"]
        and px[0]["port"] == 8006
        and px[0]["verify_ssl"]
        and not px[0].get("allow_writes", True),
        "Endpoint PVE côté backend absent ou inscriptible",
    )
    cluster = check_pve(c)
    resources = pve_call(c, "/cluster/resources?type=vm")
    inventory = backend(s, "/proxmox/cluster/resources?type=vm")
    require(
        isinstance(inventory, list)
        and len(inventory) == 1
        and set(inventory[0]) == {cluster["name"]}
        and resource_ids(inventory[0][cluster["name"]]) == resource_ids(resources),
        "Le backend et PVE ne présentent pas le même inventaire du cluster",
    )
    if inventory_source is not None:
        inventory_source.update(rows=resources, cluster=cluster)
    return {
        "netbox": "authentifié",
        "proxbox": "sonde authentifiée",
        "pve": "lecture vérifiée",
        "cluster": cluster,
        "detected": len(resources),
    }


def inventory_policy(c, cluster):
    cid = worker("cluster", {"id": c["netbox_cluster_id"], "name": cluster["name"]})["id"]
    cfg = {k: c[k] for k in ("guests", "vrfs", "nodes")}
    cfg.update(cluster_name=cluster["name"], netbox_cluster_id=cid, mode=c["sync"]["mode"])
    facts = {
        "settings": c["sync"],
        "cluster": cluster,
        "bindings": cfg,
        "sdn": c.get("sdn", False),
        "targets": digest(json.loads(secure(ETC / "targets.approved.json"))),
    }
    return cfg, digest(facts)


def inventory_action(c, s, approved, automatic=False):
    source = {}
    health(c, s, source)
    cluster = source["cluster"]
    cfg, policy = inventory_policy(c, cluster)
    path = DATA / "preview.json"
    if automatic:
        require(
            c["sync"]["enabled"] and secure(ETC / "sync.approved") == policy,
            "Politique non autorisée ou modifiée, nouvelle prévisualisation obligatoire",
        )
    elif approved:
        saved = json.loads(secure(path))
        require(
            saved["digest"] == approved
            and saved["policy"] == policy
            and 0 <= time.time() - saved["time"] <= 900,
            "Prévisualisation absente, périmée ou divergente",
        )
    return batch(c, source, cfg, policy, approved, automatic)


def batch(c, source, cfg, policy, approved, automatic, extra=None):
    cluster = source["cluster"]
    path = DATA / "preview.json"
    rows = source["rows"]
    guests, failures = (
        collect(c, cluster, rows)
        if not extra
        or set(c["categories"])
        & {"vm", "ip", "primary", "disks", "prefixes", "vlans", "cables", "topology"}
        else ([], [])
    )
    if extra:
        from observations import gather

        extra["observations"] = gather(
            extra["options"], guests, extra.pop("diode"), extra["categories"]
        )
        extra["observations"]["errors"].extend(extra.pop("errors"))
        extra["observations"]["host_networks"] = c.get("host_networks", {})
    ledger = DATA / ("seen-" + digest([cluster["name"], cfg["netbox_cluster_id"]]) + ".json")
    history = json.loads(secure(ledger)) if ledger.exists() else {}
    seen = {str(row["vmid"]) for row in rows}
    missing = sorted(set(history) - seen)
    for i in missing:
        history[i]["missing"] = True
    accepted = []
    for g in guests:
        prev = history.get(g["id"])
        if prev and (prev.get("missing") or prev["identity"] != g["identity"]):
            failures.append(g["id"] + ": VMID réapparu ou réutilisé, action humaine requise")
        else:
            accepted.append(g)
    if approved or automatic:
        current = pve_call(c, "/cluster/resources?type=vm")

        def signature(data):
            return sorted(
                (
                    str(r["vmid"]),
                    r["node"],
                    r.get("uid"),
                    r.get("name"),
                    r.get("tags"),
                    r.get("template"),
                )
                for r in data
            )

        require(
            signature(current) == signature(rows),
            "Inventaire modifié pendant la collecte, lot reporté",
        )
    result = worker(
        "inventory21" if extra else "inventory",
        {
            **(extra or {}),
            "fabric": c.get("fabric", []),
            "config": cfg,
            "guests": accepted,
            "failures": failures,
            "approve": approved,
            "automatic": automatic,
            "missing": missing,
            "previous": {k: x.get("pk") for k, x in history.items()},
        },
    )
    if approved or automatic:
        for g in accepted:
            if g["id"] in result["inventoried"]:
                history[g["id"]] = {
                    "identity": g["identity"],
                    "missing": False,
                    "pk": result["links"][g["id"]],
                }
        atomic(ledger, canonical(history))
    elif not extra:
        atomic(path, canonical({"digest": result["digest"], "policy": policy, "time": time.time()}))
    result.update(policy=policy, detected=len(rows), eligible=len(guests), members=cluster["nodes"])
    return result
