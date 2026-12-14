"""Normaliser les faits de l'inventaire. Pas de commandes sur les invités."""

import ipaddress as ip
import re
from collections import defaultdict
from decimal import Decimal
from urllib.parse import unquote

from common import require


def parts(raw):
    return dict(p.split("=", 1) for p in raw.split(",") if "=" in p)


def size_bytes(value):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([KMGTPE]?)", value.upper())
    if not m:
        return None
    size = Decimal(m[1]) * (1024 ** " KMGTPE".index(m[2]))
    if size > 0 and size == int(size):
        return int(size)
    return None


def drives(conf, kind):
    table = {}
    pattern = (
        r"(?:scsi|virtio|sata|ide|efidisk|tpmstate|unused)\d+"
        if kind == "qemu"
        else r"(?:rootfs|(?:mp|unused)\d+)"
    )
    for slot, raw in sorted(conf.items()):
        if not re.fullmatch(pattern, slot):
            continue
        d = parts(raw)
        vol = d.get("file", d.get("volume", raw.split(",")[0]))
        category = "data" if kind == "qemu" else ("rootfs" if slot == "rootfs" else "mount")
        if slot.startswith("unused"):
            category = "unused"
        elif slot.startswith("efi"):
            category = "efi"
        elif slot.startswith("tpm"):
            category = "tpm"
        elif "cloudinit" in vol.lower():
            category = "cloudinit"
        elif d.get("media") == "cdrom" or vol.lower().endswith(".iso") or vol == "none":
            category = "cdrom"
        elif vol.startswith("/"):
            category = "bind" if kind == "lxc" else "passthrough"
        elif ":" not in vol:
            category = "unknown"
        table[slot] = {
            "class": category,
            "volume": vol,
            "storage": vol.partition(":")[0] if ":" in vol else None,
            "serial": unquote(d.get("serial", "")) or None,
            "bytes": size_bytes(d.get("size", "")),
            "bus": slot.rstrip("0123456789"),
            **{
                k: d[k]
                for k in (
                    "backup",
                    "cache",
                    "discard",
                    "ssd",
                    "format",
                    "mp",
                    "ro",
                    "replicate",
                    "shared",
                )
                if k in d
            },
        }
    return table


def facts(nics, conf, kind, agent, warnings):
    """Séparer intention de configuration et état courant. Pas de masque implicite."""
    by_mac = {n["mac"]: n for n in nics.values()}
    for key, raw in conf.items():
        if not re.fullmatch("net[0-9]+", key):
            continue
        opts = parts(raw)
        nic = nics[opts["name"] if kind == "lxc" and "name" in opts else key]
        cfg = opts if kind == "lxc" else parts(conf.get("ipconfig" + key[3:], ""))
        nic["config"] = {k: cfg[k] for k in ("gw", "gw6", "ip", "ip6") if k in cfg}
        nic.update({k: opts[k] for k in ("mtu", "link_down") if k in opts})
        nic["evidence"] = {
            a: ["lxc-config" if kind == "lxc" else "cloud-init"] for a in nic["addresses"]
        }
        for k in ["ip", "ip6"]:
            if cfg.get(k) and "/" not in cfg[k] and cfg[k] not in ("auto", "dhcp", "manual"):
                warnings.append(f"{key}: adresse sans masque, contexte insuffisant")
    for item in agent:
        mac = (item.get("hardware-address") or item.get("hwaddr") or "").upper()
        n = by_mac.get(mac)
        if not n:
            if item.get("name") != "lo":
                warnings.append("Interface invitée sans MAC Proxmox concordante")
            continue
        n["guest_name"] = item.get("name")
        addresses = []
        for a in item.get("ip-addresses", []):
            if a.get("ip-address") and a.get("prefix") is not None:
                addresses.append(f"{a['ip-address']}/{a['prefix']}")
            else:
                warnings.append("Adresse courante sans masque, ignorée")
        for field in ("inet", "inet6"):
            if item.get(field):
                if "/" in item[field]:
                    addresses.append(item[field])
                else:
                    warnings.append("Adresse LXC sans masque, ignorée")
        for value in addresses:
            try:
                addr = ip.ip_interface(value)
            except ValueError:
                warnings.append("Adresse courante illisible")
                continue
            if usable(addr.ip):
                n["evidence"][str(addr)] = ["qga" if kind == "qemu" else "lxc-live"] + n[
                    "evidence"
                ].get(str(addr), [])
    for n in nics.values():
        n["addresses"] = sorted(n["evidence"])
        for a in n["addresses"]:
            current = ip.ip_interface(a)
            if set(n["evidence"][a]) <= {"cloud-init", "lxc-config"} and any(
                ip.ip_interface(o).version == current.version
                and set(n["evidence"][o]) & {"qga", "lxc-live"}
                for o in n["addresses"]
            ):
                n.setdefault("disputed", []).append(a)
                warnings.append("Adresse configurée absente du relevé courant, création différée")


def usable(a):
    return not (
        a.is_loopback
        or a.is_link_local
        or a.is_multicast
        or a.is_unspecified
        or str(a) == "255.255.255.255"
        or getattr(a, "ipv4_mapped", None)
        or getattr(a, "scope_id", None)
    )


def context(cfg, src):
    matches = []
    for rule in cfg["context"]:
        if all(
            rule[k] == src.get(k) for k in {"bridge", "device", "interface", "vid"} & rule.keys()
        ):
            matches.append(rule)
    if not matches:
        return {}
    depth = max(len({"interface", "vid"} & r.keys()) for r in matches)
    best = [r for r in matches if len({"interface", "vid"} & r.keys()) == depth]
    require(len(best) == 1, "Contexte réseau ambigu")
    return best[0]


def edges(records):
    """Une paire de noms ne prouve ni l'identité des ports ni le support physique."""
    adj = defaultdict(set)
    obs = defaultdict(set)
    for r in records:
        a, b = tuple(r["a"]), tuple(r["b"])
        adj[a].add(b)
        adj[b].add(a)
        obs[(a, b)].add(r["protocol"])
    for a, b in sorted({tuple(sorted(link)) for link in obs}):
        fwd, rev = obs[a, b], obs[b, a]
        if len(adj[a]) > 1 or len(adj[b]) > 1 or a[0] == b[0]:
            state = "conflictuel"
        elif (fwd & {"lldp", "cdp"}) and (rev & {"lldp", "cdp"}):
            state = "confirmé"
        elif (fwd | rev) & {"lldp", "cdp"}:
            state = "probable"
        else:
            state = "incertain"
        yield dict(a=list(a), b=list(b), confidence=state, protocols=sorted(fwd | rev))
