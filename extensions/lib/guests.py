"""Lecture des seuls invités autorisés sur les routes GET de PVE 9."""

import ipaddress
import re

from common import Failure, digest, request, require, secure
from scope import selected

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
        for key_name in ("bridge", "tag", "trunks"):
            if key_name in parts:
                nics[name][key_name] = parts[key_name]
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
        f"https://{c['pve_host']}:8006/api2/json{path}", headers=headers, ca=c["trust_file"], pve=c
    )["data"]


def check_pve(c):
    require(str(pve_call(c, "/version")["version"]).startswith("9."), "PVE 9 requis")
    rights = pve_call(c, "/access/permissions")
    permitted = {"VM.Audit", "VM.GuestAgent.Audit", "Sys.Audit"}
    if c.get("sdn"):
        permitted.add("SDN.Audit")
    require(
        {"VM.Audit", "Sys.Audit"} <= set(rights.get("/", {}))
        and all(set(perms) <= permitted for perms in rights.values()),
        "Privilèges PVE insuffisants ou excessifs",
    )
    require(not c.get("sdn") or "SDN.Audit" in rights["/"], "SDN.Audit requis")
    cluster = pve_call(c, "/cluster/status")
    named = [v for v in cluster if v["type"] == "cluster"]
    nodes = [v for v in cluster if v["type"] == "node"]
    require(
        len(named) == 1
        and (not c["cluster_name"] or named[0]["name"] == c["cluster_name"])
        and re.fullmatch(r"[a-zA-Z0-9._-]+", named[0]["name"])
        and named[0].get("quorate") == 1
        and nodes
        and (not c["expected_nodes"] or len(nodes) == c["expected_nodes"])
        and all(i.get("online") == 1 for i in nodes),
        "Cluster, quorum ou nombre de nœuds inattendu",
    )

    members = sorted(i["name"] for i in nodes)
    require(len(set(members)) == len(members), "Nœud en double")
    return {
        "name": named[0]["name"],
        "cluster_id": named[0].get("cluster-id"),
        "nodes": members,
        "privileges": sorted(rights["/"]),
    }


def resource_ids(rows):
    require(isinstance(rows, list), "Liste des ressources PVE absente")
    ids = set()
    for r in rows:
        key = r.get("id") or f"{r['type']}/{r['vmid']}"
        require(
            isinstance(key, str) and re.fullmatch(r"(qemu|lxc)/[1-9]\d*", key) and key not in ids,
            "ID PVE dupliqué ou inconnu",
        )
        ids.add(key)
    return ids


def collect_one(c, row, cluster):
    kind = row["type"]
    vmid = str(row["vmid"])
    node = row["node"]
    require(
        kind in ("lxc", "qemu")
        and node in cluster["nodes"]
        and re.fullmatch(r"[A-Za-z0-9_.-]+", node),
        "Nœud ou type inattendu",
    )
    prefix = f"/nodes/{node}/{kind}/{int(vmid)}"
    conf = pve_call(c, prefix + "/config?current=1")
    if conf.get("template") or not selected(c, vmid, conf.get("tags")):
        return None
    require(not conf.get("lock"), "Invité verrouillé ou en migration")
    agent = []
    warnings = []
    if (
        kind == "qemu"
        and row.get("status") == "running"
        and str(conf.get("agent", "")).split(",")[0] in ("1", "enabled=1")
    ):
        try:
            agent = pve_call(c, prefix + "/agent/network-get-interfaces")["result"]
        except Failure:
            warnings.append("Agent invité indisponible")
    name = conf.get("hostname" if kind == "lxc" else "name") or row.get("name")
    require(name and (not row.get("name") or name == row["name"]), "Nom absent ou incohérent")
    nics = networks(conf, kind, agent)
    uid = row.get("uid") or conf.get("uid")
    uuid = re.search(r"(?:^|,)uuid=([0-9a-fA-F-]{36})(?:,|$)", conf.get("smbios1", ""))
    created = re.search(r"(?:^|,)ctime=(\d+)", conf.get("meta", ""))
    identity = (
        {"uid": uid}
        if uid
        else {"uuid": uuid.group(1).lower()}
        if uuid
        else {"ctime": created.group(1)}
        if created
        else {"macs": sorted(x["mac"] for x in nics.values())}
    )
    if not any(identity.values()):
        warnings.append("Aucun identifiant de génération, changements ultérieurs bloqués")
    resources = {}
    for key, source, factor in [("memory", "maxmem", 1048576), ("vcpus", "maxcpu", 1)]:
        value = row.get(source)
        if isinstance(value, (int, float)) and value > 0:
            resources[key] = int(value / factor) if factor > 1 else value
    status = {
        "running": "active",
        "stopped": "offline",
        "paused": "paused",
        "suspended": "paused",
    }.get(row.get("status"))
    if status:
        resources["status"] = status
    # maxdisk désigne souvent uniquement le volume racine. Il ne représente pas un total fiable.
    return {
        "id": vmid,
        "kind": kind,
        "name": name,
        "node": node,
        "nics": nics,
        "warnings": warnings,
        "identity": digest([cluster.get("cluster_id"), kind, identity])
        if any(identity.values())
        else None,
        "resources": resources,
        "root_disk_bytes": row.get("maxdisk"),
    }


def collect(c, cluster, rows):
    results = []
    failures = []
    seen = set()
    for row in sorted(rows, key=lambda a: int(a["vmid"])):
        vmid = str(row["vmid"])
        require(vmid not in seen and re.fullmatch("[1-9][0-9]*", vmid), "VMID ambigu")
        seen.add(vmid)
        if row.get("template") or not selected(c, vmid, row.get("tags")):
            continue
        try:
            guest = collect_one(c, row, cluster)
            if guest:
                results.append(guest)
        except (Failure, ValueError, TypeError, KeyError) as err:
            failures.append(
                f"{vmid}: "
                + (str(err) if isinstance(err, Failure) else "Données invité incohérentes")
            )
    missing = (
        set(c["guests"])
        if c["sync"]["mode"] == "manual"
        else set(map(str, c["sync"]["ids"]))
        if c["sync"]["mode"] == "list"
        else set()
    ) - seen
    failures.extend(f"{i}: introuvable" for i in sorted(missing) if selected(c, i))
    if c.get("sdn"):
        zones = {z["zone"]: z["type"] for z in pve_call(c, "/cluster/sdn/zones?running=1")}
        nets = {n["vnet"]: n for n in pve_call(c, "/cluster/sdn/vnets?running=1")}
        for guest in results:
            for nic in guest["nics"].values():
                n = nets.get(nic.get("bridge"))
                if not n:
                    continue
                kind = zones.get(n["zone"])
                nic["sdn"] = {"zone": n["zone"], "type": kind}
                if kind in ("vxlan", "vlan") and "tag" in n:
                    nic["sdn"]["vni" if kind == "vxlan" else "vlan"] = n["tag"]
    return results, failures
