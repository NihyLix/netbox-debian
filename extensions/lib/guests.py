"""Lecture des seuls invités autorisés sur les routes GET de PVE 9."""

import ipaddress
import re

from common import Failure, request, require, secure

MAC = re.compile(r"(?i)^(?:[0-9a-f]{2}:){5}[0-9a-f]{2}$")


def networks(config, kind, agent):
    nics = {}
    by_mac = {}
    for key, value in sorted(config.items()):
        if not re.fullmatch(r"net[0-9]+", key):
            continue
        parts = dict(s.split("=", 1) for s in value.split(",") if "=" in s)
        macs = [v.upper() for v in parts.values() if MAC.fullmatch(v)]
        require(len(macs) == 1 and macs[0] not in by_mac, f"MAC absente ou ambiguë sur {key}")
        mac = macs[0]
        name = parts.get("name", key) if kind == "lxc" else key
        require(name and name not in nics, "Nom de NIC ambigu")
        addresses = []
        if kind == "lxc":
            addresses = [v for k, v in parts.items() if k in ("ip", "ip6") and "/" in v]
        if kind == "qemu":
            info = config.get("ipconfig" + key[3:], "")
            addresses = [
                v.split("=", 1)[1]
                for v in info.split(",")
                if v.startswith(("ip=", "ip6=")) and "/" in v
            ]
        nics[name] = {"mac": mac, "addresses": set(addresses)}
        by_mac[mac] = name
    for item in agent:
        name = by_mac.get(item.get("hardware-address", "").upper())
        if not name:
            continue
        for ip in item.get("ip-addresses", []):
            nics[name]["addresses"].add(f"{ip['ip-address']}/{ip['prefix']}")
    for nic in nics.values():
        parsed = [ipaddress.ip_interface(v) for v in nic["addresses"]]
        nic["addresses"] = sorted(
            {
                str(v)
                for v in parsed
                if not (
                    v.ip.is_loopback
                    or v.ip.is_link_local
                    or v.ip.is_multicast
                    or v.ip.is_unspecified
                )
            }
        )
    return nics


def pve_call(c, path):
    token = secure(c["pve_secret_file"])
    headers = {"Authorization": f"PVEAPIToken={c['pve_user']}!{c['pve_token_name']}={token}"}
    return request(
        f"https://{c['pve_host']}:8006/api2/json{path}", headers=headers, ca=c["trust_file"]
    )["data"]


def check_pve(c):
    require(str(pve_call(c, "/version")["version"]).startswith("9."), "PVE 9 requis")
    rights = pve_call(c, "/access/permissions")
    permitted = {"VM.Audit", "VM.GuestAgent.Audit", "Sys.Audit"}
    require(
        {"VM.Audit", "Sys.Audit"} <= set(rights.get("/", {}))
        and all(set(perms) <= permitted for perms in rights.values()),
        "Privilèges PVE insuffisants ou excessifs",
    )
    cluster = pve_call(c, "/cluster/status")
    named = [v for v in cluster if v["type"] == "cluster"]
    nodes = [v for v in cluster if v["type"] == "node"]
    require(
        len(named) == 1
        and named[0]["name"] == c["cluster_name"]
        and named[0].get("quorate") == 1
        and len(nodes) == c["expected_nodes"]
        and all(i.get("online") == 1 for i in nodes),
        "Cluster, quorum ou nombre de nœuds inattendu",
    )


def collect(c):
    check_pve(c)
    rows = pve_call(c, "/cluster/resources?type=vm")
    results = []
    seen = set()
    for row in sorted(rows, key=lambda a: int(a["vmid"])):
        vmid = str(row["vmid"])
        kind = row["type"]
        node = row["node"]
        if vmid not in c["guests"]:
            continue
        require(
            vmid not in seen and kind in ("lxc", "qemu") and re.fullmatch(r"[A-Za-z0-9_.-]+", node),
            "Identité ambiguë ou type inconnu",
        )
        seen.add(vmid)
        prefix = f"/nodes/{node}/{kind}/{int(vmid)}"
        conf = pve_call(c, prefix + "/config")
        agent = []
        warnings = []
        require(
            not conf.get("template") and not conf.get("lock"), f"Invité {vmid} verrouillé ou modèle"
        )
        if (
            kind == "qemu"
            and row.get("status") == "running"
            and str(conf.get("agent", "")).split(",")[0] in ("1", "enabled=1")
        ):
            try:
                agent = pve_call(c, prefix + "/agent/network-get-interfaces")["result"]
            except Failure as err:
                warnings.append(f"Agent invité indisponible pour {vmid} ({err})")
        name = conf.get("hostname" if kind == "lxc" else "name") or row.get("name")
        require(name and name == row.get("name"), "Nom incohérent, relancer après migration HA")
        results.append(
            {
                "id": vmid,
                "kind": kind,
                "name": name,
                "node": node,
                "nics": networks(conf, kind, agent),
                "warnings": warnings,
            }
        )
    require(seen == set(c["guests"]), "VMID attendu absent ou invisible avec ce jeton")
    return results
