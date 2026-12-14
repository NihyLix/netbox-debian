"""Configuration, E/S atomiques et HTTP à destination fixe. Python 3.13."""

import hashlib
import ipaddress
import json
import os
import re
import socket
import ssl
import stat
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ETC = Path("/etc/netbox-integrations")
DATA = Path("/var/lib/netbox-integrations")
BASE = Path("/etc/netbox-deploy")
CURRENT = Path("/opt/netbox-managed/current")


class Failure(RuntimeError):
    pass


def require(pred, message):
    if not pred:
        raise Failure(message)


def atomic(path, content, mode=0o600, gid=None):
    path = Path(path)
    if isinstance(content, str):
        content = content.encode()
    if path.is_symlink():
        raise Failure(f"Lien symbolique refusé : {path}")
    if (
        path.exists()
        and path.read_bytes() == content
        and stat.S_IMODE(path.stat().st_mode) == mode
        and (gid is None or path.stat().st_gid == gid)
    ):
        return False
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".")
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(fd, mode)
            if gid is not None:
                os.fchown(fd, -1, gid)
            stream.write(content)
            stream.flush()
            os.fsync(fd)
        os.replace(tmp, path)
        dfd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return True


def secure(path):
    p = Path(path)
    s = p.lstat()
    require(
        stat.S_ISREG(s.st_mode) and s.st_uid == 0 and stat.S_IMODE(s.st_mode) in (0o400, 0o600),
        f"{p} doit appartenir à root en mode 0600 ou 0400",
    )
    return p.read_text().strip()


def canonical(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def digest(data):
    return hashlib.sha256(canonical(data).encode()).hexdigest()


def host(value):
    require(
        isinstance(value, str)
        and len(value) <= 253
        and re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", value),
        "Hôte IPv4 ou DNS en minuscules requis",
    )
    return value


def load_config():
    from catalog import parse
    from scope import configure

    config = configure(parse(ETC / "site.toml"))
    lines = (BASE / "site.env").read_text().splitlines()
    names = [
        l.partition("=")[2].strip('"') for l in lines if l.startswith(("NETBOX_HOST=", "FQDN="))
    ]
    require(len(names) == 1, "Hôte NetBox ambigu dans site.env")
    config["netbox_host"] = host(names[0])
    require(
        type(config["proxbox"]) is bool
        and type(config["discovery_enabled"]) is bool
        and (config["proxbox"] or config["discovery_enabled"]),
        "Sélectionner au moins une extension",
    )
    if config["proxbox"]:
        host(config["pve_host"])
        require(
            re.fullmatch(r"[A-Za-z0-9._-]*", config["cluster_name"]) and config["operator"],
            "Nom de cluster ou opérateur invalide",
        )
    for key in ("netbox_cluster_id", "expected_nodes", "min_free_gib", "min_ram_gib"):
        require(
            type(config[key]) is int and config[key] >= int(key.startswith("min_")),
            f"{key} invalide",
        )
    require(
        re.fullmatch(r"[\w.-]+@pve", config["pve_user"])
        and re.fullmatch(r"[\w.-]+", config["pve_token_name"]),
        "Identité PVE invalide",
    )
    net = ipaddress.IPv4Network(config["bridge_subnet"])
    require(
        24 <= net.prefixlen <= 28
        and any(
            net.subnet_of(ipaddress.IPv4Network(allowed))
            for allowed in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
        ),
        "Bridge privé /24 à /28 requis",
    )
    for key in ("pve_secret_file", "trust_file"):
        require(Path(config[key]).is_absolute(), f"Chemin absolu requis pour {key}")
    for key, val in config["guests"].items():
        require(
            re.fullmatch(r"[1-9][0-9]+", key) and type(val) is int and val >= 0,
            "Association VMID/ID invalide",
        )
    mapped = [v for v in config["guests"].values() if v]
    require(len(mapped) == len(set(mapped)), "Deux VMID pointent vers le même ID")
    for prefix, v in config["vrfs"].items():
        try:
            ipaddress.ip_network(prefix)
        except ValueError:
            raise Failure(f"[vrfs] {prefix} : préfixe invalide ou clé mal placée") from None
        require(type(v) is int and v >= 0, "ID VRF invalide")
    return config


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request(
    url,
    method="GET",
    data=None,
    headers=None,
    ca=None,
    timeout=20,
    form=False,
    public=False,
    pve=None,
):
    from pve_tls import context, transport_error

    dest = urllib.parse.urlsplit(url)
    if pve is not None:
        require(
            dest.path.startswith("/api2/json/") and method == "GET" and not public,
            "Requête hors périmètre PVE",
        )
        ctx = context(pve, dest.hostname, dest.port)
    else:
        ctx = ssl.create_default_context(cafile=str(ca) if ca else None)
    require(urllib.parse.urlsplit(url).scheme == "https", "Transport HTTPS requis")
    h = dict(headers or {})
    body = None
    if data is not None:
        body = (urllib.parse.urlencode(data) if form else json.dumps(data)).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    if public:
        require(
            not headers
            and method == "GET"
            and data is None
            and urllib.parse.urlsplit(url).hostname in ("api.github.com", "pypi.org"),
            "Proxy réservé aux métadonnées publiques",
        )
    client = urllib.request.build_opener(
        urllib.request.ProxyHandler() if public else urllib.request.ProxyHandler({}),
        NoRedirect(),
        urllib.request.HTTPSHandler(context=ctx),
    )
    path = urllib.parse.urlsplit(url).path
    try:
        with client.open(req, timeout=timeout) as response:
            raw = response.read(32 * 1024 * 1024 + 1)
            require(len(raw) <= 32 * 1024 * 1024, "Réponse trop volumineuse")
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        label = {
            401: "authentification refusée",
            403: "accès interdit",
            409: "conflit",
            429: "limitation de débit",
            502: "passerelle",
            503: "service indisponible ou clé inaccessible",
            504: "délai amont",
        }.get(e.code, "erreur HTTP")
        raise Failure(f"{method} {path} : HTTP {e.code} ({label})") from None
    except (OSError, ValueError) as e:
        raise Failure(f"{method} {path} : {transport_error(e)}") from None


def bearer(raw):
    require(re.fullmatch(r"nbt_[A-Za-z0-9]+\.[A-Za-z0-9]+", raw), "Jeton NetBox v2 complet attendu")
    return {"Authorization": "Bearer " + raw}


def address(name):
    try:
        ips = {a[4][0] for a in socket.getaddrinfo(name, None, socket.AF_INET)}
    except socket.gaierror:
        raise Failure("Résolution DNS impossible pour " + name) from None
    require(len(ips) == 1, f"{name} doit avoir une IPv4 de gestion non ambiguë")
    return ips.pop()
