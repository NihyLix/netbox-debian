"""Lecture des deux configurations. Aucun secret ni objet de site dans les rapports."""

import csv
import io
import ipaddress as ip
import re
import tomllib
from pathlib import Path

from common import ETC, ROOT, Failure, atomic, require, secure
from scope import DEFAULTS, schedule, targets

FILE = ETC / "inventory.toml"
TEMPLATE = ROOT / "config/inventory.example.toml"
CATEGORIES = set(tomllib.loads(TEMPLATE.read_text())["minutes"]) - {"conflicts"}
NETWORK = {"site": int, "group": int, "vid": int}
SUBNET = dict(prefix=str, vrf=str, role=int, status=str, description=str, gateway=str, **NETWORK)
SCHEMA = {
    "routing": (dict(key=str, name=str, id=int, rd=str, description=str), "key name"),
    "context": (dict(bridge=str, device=str, interface=str, vrf=str, **NETWORK), ""),
    "vlan": (dict(name=str, status=str, description=str, **NETWORK), "vid name"),
    "subnet": (SUBNET, "prefix vrf"),
    "priority": (dict(prefix=str, vrf=str, vid=int, interface=str), ""),
    "storage": (dict(vmid=int, volume=str, alias=str), "vmid volume alias"),
    "device": (
        dict(
            key=str,
            id=int,
            name=str,
            serial=str,
            site=int,
            role=int,
            model=int,
            feed=str,
            source=str,
            file=str,
            ports=dict,
            bindings=dict,
        ),
        "key name serial site",
    ),
    "observation": (dict(file=str, source=str), "file source"),
}


def parse(path):
    try:
        return tomllib.loads(secure(path))
    except tomllib.TOMLDecodeError as e:
        # Ne pas afficher la ligne elle-même (secret possible).
        pos = re.search(r"at line \d+, column \d+", str(e))
        raise Failure(
            f"{path.name} syntaxe TOML {pos[0] if pos else 'en fin de fichier'}"
        ) from None


def fields(obj, schema, where, mandatory=()):
    require(type(obj) is dict, f"{where} table attendue")
    for key in mandatory:
        require(key in obj, f"{where}.{key} manquant")
    for k, v in obj.items():
        require(k in schema, f"{where}.{k} inconnu ou mal positionné")
        require(type(v) is schema[k], f"{where}.{k} type attendu {schema[k].__name__}")


def network(s, where):
    try:
        require("/" in s, where + " longueur de préfixe manquante")
        return ip.ip_network(s)
    except ValueError:
        raise Failure(where + " CIDR invalide ou bits hôte non nuls") from None


def file_ok(s, where):
    require(Path(s).is_absolute() and Path(s).is_file(), where + " chemin absolu inexistant")
    require(Path(s).stat().st_size <= 16777216, where + " fichier trop volumineux")
    return secure(s)


def site_check():
    raw = parse(ETC / "site.toml")
    model = tomllib.loads((ROOT / "config/site.example.toml").read_text())
    fields(
        raw,
        {k: type(v) for k, v in model.items()},
        "site",
        "operator proxbox discovery_enabled pve_user pve_token_name pve_secret_file trust_file bridge_subnet min_free_gib min_ram_gib".split(),
    )
    if raw["proxbox"]:
        require("pve_host" in raw, "site.pve_host manquant")
        file_ok(raw["pve_secret_file"], "site.pve_secret_file")
    for k in ["trust_file"] + (["pve_ca_file"] if raw.get("pve_tls") == "legacy-ca" else []):
        require(
            k in raw and Path(raw[k]).is_absolute() and Path(raw[k]).is_file(),
            "site." + k + " chemin manquant ou inexistant",
        )
    for table in ["sync", "timers", "discovery"]:
        spec = DEFAULTS if table == "sync" else model[table]
        fields(raw.get(table, {}), {k: type(v) for k, v in spec.items()}, table)
    for table in ("nodes", "guests", "vrfs"):
        for key, v in raw.get(table, {}).items():
            require(
                key not in model and type(v) is int and v >= 0,
                f"[{table}] {key} mal placé ou ID invalide",
            )
            if table == "vrfs":
                network(key, f"[vrfs] {key}")
    require("discovery" in raw, "[discovery] manquant")
    if raw["discovery_enabled"]:
        d = raw["discovery"]
        for key in ["ip", "snmp", "ssh", "allowed", "exclude"]:
            require(
                all(type(v) is str for v in d.get(key, [])),
                f"discovery.{key} liste de chaînes attendue",
            )
        for mode in ("ip", "snmp", "ssh"):
            require(mode in d and "allowed" in d, f"[discovery] {mode} et allowed requis")
            try:
                targets(d, mode)
                schedule(d, mode)
            except (TypeError, ValueError):
                raise Failure("[discovery] réseau incorrect pour " + mode) from None
        for opt in (["credentials_file"] if d["snmp"] or d["ssh"] else []) + (
            ["known_hosts_file"] if d["ssh"] else []
        ):
            require(opt in d and Path(d[opt]).is_file(), f"discovery.{opt} introuvable")


def read(path=FILE):
    raw = parse(path)
    defaults = tomllib.loads(TEMPLATE.read_text())
    fields(
        raw,
        {k: type(v) for k, v in defaults.items()} | dict.fromkeys(SCHEMA, list),
        "inventory",
        ["enabled"],
    )
    c = defaults | raw
    fields(c["minutes"], dict.fromkeys(defaults["minutes"], int), "minutes")
    c["minutes"] = defaults["minutes"] | c["minutes"]
    for k, n in c["minutes"].items():
        require(1 <= n <= 10080, f"minutes.{k} hors 1..10080")
    for k, lo, hi in [
        ("workers", 1, 8),
        ("attempts", 1, 3),
        ("timeout", 3, 60),
        ("max_age", 1, 1440),
    ]:
        require(lo <= c[k] <= hi, f"inventory.{k} hors {lo}..{hi}")
    for k in ["enabled", "disk_classes", "exclude_interfaces", "exclude_networks"]:
        require(
            all(type(s) is str and s for s in c[k]) and len(set(c[k])) == len(c[k]),
            k + " liste de chaînes uniques attendue",
        )
    require(set(c["enabled"]) <= CATEGORIES, "inventory.enabled catégorie inconnue")
    require(
        set(c["disk_classes"]) <= {"data", "rootfs", "mount", "efi", "tpm"},
        "inventory.disk_classes incorrect",
    )
    for n in c["exclude_networks"]:
        network(n, "exclude_networks")
    if c["csv"]:
        reader = csv.DictReader(io.StringIO(file_ok(c["csv"], "csv")))
        require(
            reader.fieldnames
            and set(reader.fieldnames) == set(SUBNET)
            and len(reader.fieldnames) == len(SUBNET),
            "En-tête CSV incompatible",
        )
        for i, line in enumerate(reader, 2):
            require(
                None not in line and None not in line.values(), f"Nombre de colonnes CSV ligne {i}"
            )
            try:
                c.setdefault("subnet", []).append(
                    {k: SUBNET[k](v.strip()) for k, v in line.items() if v.strip()}
                )
            except ValueError:
                raise Failure(f"ID CSV incorrect ligne {i}") from None
    ids = {"global"}
    devices = set()
    for table, (spec, mandatory) in SCHEMA.items():
        for i, r in enumerate(c.setdefault(table, []), 1):
            w = f"{table}[{i}]"
            fields(r, spec, w, mandatory.split())
            for k, v in r.items():
                if type(v) is int:
                    require(v > 0 and (k != "vid" or v <= 4094), w + "." + k + " hors plage")
                if type(v) is str:
                    require(v.strip() and v.isprintable(), w + "." + k + " vide ou incorrect")
            if "file" in r:
                require(Path(r["file"]).is_absolute(), w + ".file chemin absolu requis")
            if table == "routing":
                require(
                    r["key"] not in ids and ("id" in r or "rd" in r),
                    w + " clé VRF répétée ou id/rd absent",
                )
                ids.add(r["key"])
            if table == "device":
                require(
                    r["key"] not in devices and ("id" in r or {"role", "model"} <= r.keys()),
                    w + " clé répétée ou id/model+role absents",
                )
                devices.add(r["key"])
                require(
                    r.get("source", "napalm") in ("napalm", "snmpv3", "ssh", "diode", "manual"),
                    w + " source invalide",
                )
                if r.get("source") == "diode":
                    require(c["diode"] and "feed" in r, w + " diode et feed requis")
                else:
                    require("file" in r, w + ".file requis")
                for k, typ in (("ports", str), ("bindings", int)):
                    require(
                        all(type(x) is typ and x for x in r.get(k, {}).values()),
                        w + "." + k + " association invalide",
                    )
            if table == "observation":
                require(r["source"] in ("arp", "dhcp", "discovery"), w + " source incorrecte")
            if table == "context":
                require(
                    ("bridge" in r) != ("device" in r)
                    and ("vrf" in r or "site" in r or "group" in r),
                    w + " contexte incomplet",
                )
            if table == "priority":
                require(r, w + " règle vide")
            if table == "vlan":
                require("site" in r or "group" in r, w + " site ou groupe obligatoire")
                require(
                    r.get("status", "active") in ("active", "reserved", "deprecated"),
                    w + " statut VLAN incorrect",
                )
            if "vrf" in r:
                require(r["vrf"] in ids, w + ".vrf inconnue")
            if "prefix" in r:
                net = network(r["prefix"], w + ".prefix")
                if table == "subnet":
                    require(
                        r.get("status", "active")
                        in ("active", "reserved", "deprecated", "container"),
                        w + " statut préfixe incorrect",
                    )
                    if "vid" in r:
                        require("site" in r or "group" in r, w + " VLAN sans contexte")
                if "gateway" in r:
                    try:
                        require(ip.ip_address(r["gateway"]) in net, w + " passerelle hors réseau")
                    except ValueError:
                        raise Failure(w + " passerelle incorrecte") from None
    for r in c["context"]:
        require("device" not in r or r["device"] in devices, "context.device inconnu")
    for table, keys in (
        ("device", ["name"]),
        ("device", ["serial"]),
        ("routing", ["rd"]),
        ("routing", ["id"]),
        ("context", ["bridge", "device", "interface", "vid"]),
        ("storage", ["vmid", "volume"]),
        ("subnet", ["vrf", "prefix"]),
        ("vlan", ["site", "group", "vid"]),
    ):
        group = [tuple(r.get(k) for k in keys) for r in c[table] if any(k in r for k in keys)]
        require(len(group) == len(set(group)), f"{table} doublon sur {','.join(keys)}")
    return c


def check_sources(c):
    from observations import external, snapshot

    for table in ("device", "observation"):
        for i, row in enumerate(c[table], 1):
            if "file" not in row:
                continue
            w = f"{table}[{i}].file"
            file_ok(row["file"], w)
            try:
                if table == "device":
                    external(row, c["max_age"])
                else:
                    values = snapshot(row["file"], c["max_age"])
                    require(
                        type(values) is list
                        and all(type(v) is dict and "address" in v and "mac" in v for v in values),
                        w + " liste mac/address attendue",
                    )
            except (TypeError, KeyError, AttributeError, ValueError):
                raise Failure(w + " structure JSON incorrecte") from None


def migrate():
    if not FILE.exists():
        atomic(FILE, TEMPLATE.read_text())
    return read(FILE)
