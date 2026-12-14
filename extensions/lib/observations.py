"""Entrées Orb/Diode et relevés JSON locaux bornés à des équipements autorisés."""

import ipaddress as ip
import json
import time
from pathlib import Path

from catalog import file_ok
from common import Failure, require
from probes import usable


def fresh(ts, age):
    return 0 <= time.time() - ts <= age * 60


def snapshot(path, age):
    require(fresh(Path(path).stat().st_mtime, age), "relevé expiré")
    return json.loads(file_ok(path, "relevé"))


def external(r, age):
    data = snapshot(r["file"], age)
    f = data["get_facts"]
    require(
        f["hostname"] == r["name"] and f["serial_number"] == r["serial"],
        "identité ou série différente",
    )
    d = {k: f[k] for k in ("vendor", "model", "os_version") if f.get(k)}
    d.update(key=r["key"], source=r.get("source", "napalm"), ports={}, neighbors=[], vlans={})
    for name, p in data["get_interfaces"].items():
        require(isinstance(name, str) and name.isprintable(), "nom de port invalide")
        facts = {
            k: p[k]
            for k in ("is_up", "is_enabled", "mtu", "lag", "lacp", "native", "trunks", "stack")
            if p.get(k) is not None
        }
        if p.get("mac_address"):
            facts["mac"] = p["mac_address"].upper()
        if p.get("speed") and p["speed"] > 0:
            facts["speed"] = int(p["speed"] * 1000)
        facts["addresses"] = []
        for family in data.get("get_interfaces_ip", {}).get(name, {}).values():
            for a, x in family.items():
                if x.get("prefix_length") is not None and usable(ip.ip_address(a)):
                    facts["addresses"].append(str(ip.ip_interface(f"{a}/{x['prefix_length']}")))
        d["ports"][name] = facts
    for v, x in data.get("get_vlans", {}).items():
        if 1 <= int(v) <= 4094 and x.get("name"):
            d["vlans"][str(int(v))] = x["name"]
    for protocol, key in (("lldp", "get_lldp_neighbors_detail"), ("cdp", "cdp")):
        for local, peers in data.get(key, {}).items():
            for peer in peers:
                if peer.get("remote_system_name") and peer.get("remote_port"):
                    d["neighbors"].append(
                        [local, peer["remote_system_name"], peer["remote_port"], protocol]
                    )
    return d


def diode(r, rows, age):
    d = dict(key=r["key"], source="diode", ports={}, neighbors=[], vlans={})

    def same(dev):
        return dev["name"] == r["name"] and dev["serial"] == r["serial"]

    found = False
    for item in sorted(rows, key=lambda a: a["ts"]):
        ts = item["ts"]
        if ts > 10**17:
            ts /= 10**9
        if not (
            item["source"] == r["feed"]
            and item["state"] in ("OPEN", "NO_CHANGES", "APPLIED")
            and fresh(ts, age)
        ):
            continue
        f = item["facts"]
        if "device" in f and same(f["device"]):
            d["model"] = f["device"]["model"]
            found = True
        if "port" in f and same(f["port"]["device"]):
            p = f["port"]
            found = True
            d["ports"][p["name"]] = {
                k: p[k]
                for k in ("type", "lag", "mtu", "mac", "speed", "native", "trunks")
                if p.get(k)
            }
            for vid, name in p["vlans"].items():
                require(d["vlans"].get(vid, name) == name, "noms de VLAN contradictoires")
                d["vlans"][vid] = name
        if "link" in f:
            a, b = f["link"]
            if same(b["device"]):
                a, b = b, a
            if same(a["device"]):
                d["neighbors"].append([a["name"], b["device"]["name"], b["name"], "diode"])
    require(found, "aucune entité Diode récente avec série vérifiée")
    return d


def gather(c, guests, rows, categories):
    failures = []
    devices = []
    names = {d["name"]: d["key"] for d in c["device"]}
    links = []
    errors = (Failure, ValueError, TypeError, KeyError, AttributeError, OSError)
    if set(categories) & {"devices", "vlans", "prefixes", "topology", "cables"}:
        for r in c["device"]:
            try:
                d = (
                    diode(r, rows, c["max_age"])
                    if r.get("source") == "diode"
                    else external(r, c["max_age"])
                )
                for local, host, remote, protocol in d.pop("neighbors"):
                    require(
                        all(type(k) is str and k.isprintable() for k in (local, host, remote)),
                        "voisin invalide",
                    )
                    links.append(
                        dict(
                            a=[d["key"], local],
                            b=[names.get(host, "?" + host), remote],
                            protocol=protocol,
                        )
                    )
                devices.append(d)
            except errors as e:
                failures.append(
                    "Équipement "
                    + r["key"]
                    + ": "
                    + (str(e) if isinstance(e, Failure) else "relevé indisponible ou invalide")
                )
    if set(categories) & {"ip", "primary", "prefixes"}:
        macs = {}
        for g in guests:
            for n in g["nics"].values():
                macs.setdefault(n["mac"], []).append(n)
        for entry in c["observation"]:
            try:
                observations = snapshot(entry["file"], c["max_age"])
                for row in observations:
                    group = macs.get(row["mac"].upper(), [])
                    if len(group) != 1:
                        continue
                    nic = group[0]
                    addr = row["address"]
                    if "/" not in addr:
                        nic.setdefault("insufficient", []).append(str(ip.ip_address(addr)))
                        continue
                    a = ip.ip_interface(addr)
                    if not usable(a.ip):
                        continue
                    nic["evidence"].setdefault(str(a), []).append(entry["source"])
                    sources = set(nic["evidence"][str(a)])
                    # Deux sources de natures distinctes + MAC unique. Pas de DHCP isolé.
                    if len(sources) >= 2 and str(a) not in nic["addresses"]:
                        nic["addresses"].append(str(a))
            except errors:
                failures.append("Source " + entry["source"] + " illisible ou expirée")
        for r in rows:
            f = r.get("facts", {})
            if r.get("state") not in ("OPEN", "NO_CHANGES", "APPLIED") or not fresh(
                r.get("ts", 0) / 10**9, c["max_age"]
            ):
                continue
            if not f.get("mac") or not f.get("address"):
                continue
            for nic in macs.get(f["mac"].upper(), []):
                if f["address"] in nic["addresses"]:
                    nic["evidence"][f["address"]].append("diode")
    return dict(devices=devices, neighbors=links, errors=failures)
