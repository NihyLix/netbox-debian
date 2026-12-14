"""Contrôles communs au déploiement Debian, aux transactions et aux minuteurs."""

import argparse
import getpass
import grp
import hashlib
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import sys
import syslog
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import components
import endpoints as ep
import pve_tls
import timing
import versions as release_info
from common import (
    BASE,
    CURRENT,
    DATA,
    ETC,
    ROOT,
    Failure,
    address,
    atomic,
    canonical,
    digest,
    load_config,
    request,
    require,
    secure,
)

APP = Path("/opt/netbox-integrations")
DB = Path("/var/lib/netbox-managed")
GATE = DB / "upgrade.pending"
PERMIT = Path("/run/netbox-deploy-allow-start")
TX = Path("/var/lib/netbox-integrations.transaction")
BACKUPS = Path("/var/backups/netbox-integrations")
STACK = DATA / "stack"
UNITS = Path("/etc/systemd/system")
MATRIX = json.loads((ROOT / "locks/matrix.json").read_text())
NB = ["netbox-managed-web", "netbox-managed-worker"]
PREFIX = "netbox-integrations-"
MANAGED = ["configuration.py", "local_requirements.txt"]
BEGIN = "# BEGIN netbox-integrations"
END = "# END netbox-integrations"
COMPOSE = [
    "docker",
    "compose",
    "--project-directory",
    str(STACK),
    "-f",
    str(STACK / "compose.json"),
]
RELEASES = CURRENT.parent / "releases"


def log(message):
    if not os.environ.get("INVOCATION_ID"):
        syslog.syslog(syslog.LOG_INFO, message)
    print(
        datetime.now().astimezone().isoformat(timespec="seconds"),
        message,
        flush=True,
        file=sys.stderr,
    )


def execute(*args, stdin=None, stdout=None, cwd=None, timeout=3600, ok=(0,), env=None):
    """Les diagnostics de tiers peuvent inclure des identifiants. Journaliser l'étape et le code."""
    proc = subprocess.run(
        list(map(str, args)),
        input=stdin,
        umask=0o022 if args[0] == "runuser" else -1,
        stdout=stdout if stdout is not None else subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        timeout=timeout,
        env=env,
    )
    if proc.returncode not in ok:
        raise Failure(f"{Path(args[0]).name} a échoué (code {proc.returncode})")
    return proc.stdout or b""


def ctl(*a):
    log("systemd " + " ".join(a))
    return execute("systemctl", *a, timeout=600)


def active(unit):
    return (
        subprocess.run(["systemctl", "is-active", "--quiet", unit], capture_output=True).returncode
        == 0
    )


def user(user, *args, **kwargs):
    return execute("runuser", "-u", user, "--", *args, **kwargs)


def manage(rel, *args):
    log("NetBox / " + " ".join(args))
    user("netbox", rel / "venv/bin/python", rel / "netbox/manage.py", *args, cwd=rel / "netbox")


def write_link(path, value):
    tmp = path.with_name("." + path.name + ".integrations")
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(value)
    os.replace(tmp, path)


def init():
    require(
        sys.stdin.isatty(), "Saisie interactive requise ou installer site.toml à partir du modèle"
    )
    require(not (ETC / "site.toml").exists(), "Configuration existante, utiliser configure")
    ETC.mkdir(mode=0o700, exist_ok=True)
    choice = input("Modules (proxbox, discovery, all) [all] : ").strip() or "all"
    require(choice in ("proxbox", "discovery", "all"), "Choix inconnu")
    data = (
        (ROOT / "config/site.example.toml")
        .read_text()
        .replace("proxbox = true", "proxbox = " + str(choice != "discovery").lower())
        .replace(
            "discovery_enabled = true", "discovery_enabled = " + str(choice != "proxbox").lower()
        )
    )
    if choice != "discovery":
        for k, label in [
            ("operator", "Utilisateur NetBox habilité"),
            ("pve_host", "DNS ou IPv4 PVE"),
            ("pve_user", "Compte PVE [netbox-inventory@pve]"),
            ("pve_token_name", "Nom du jeton [inventory]"),
        ]:
            v = input(label + " : ").strip()
            if v:
                data = re.sub(
                    "^" + k + " = .*", lambda _: k + " = " + json.dumps(v), data, flags=re.M
                )
        secret = (
            secure(ETC / "pve.secret")
            if (ETC / "pve.secret").exists()
            else getpass.getpass("Secret du jeton PVE : ").strip()
        )
        require(bool(secret), "Secret vide")
        atomic(ETC / "pve.secret", secret)
    atomic(ETC / "site.toml", data)
    log("Configuration créée. VMID, VRF et cibles de découverte sont vides par défaut.")


def selected(c):
    return [
        k
        for k, on in [
            ("netbox_proxbox", c["proxbox"]),
            ("netbox_diode_plugin", c["discovery_enabled"]),
        ]
        if on
    ]


def read_version(rel=CURRENT):
    v = (rel / ".deployed-version").read_text().strip().removeprefix("v")
    check_version(rel, v)
    return v


def check_version(rel, v):
    require(v in MATRIX["netbox"], f"NetBox {v} hors matrice, bascule bloquée")
    require(
        hashlib.sha256((rel / "requirements.txt").read_bytes()).hexdigest()
        == MATRIX["netbox"][v]["requirements"],
        "Empreinte requirements.txt inconnue",
    )


def strip_block(data):
    require(
        data.count(BEGIN) == data.count(END) <= 1, "Bloc de configuration incomplet ou dupliqué"
    )
    if BEGIN not in data:
        return data
    first, middle = data.split(BEGIN)
    last = middle.split(END)[1]
    return first + last.removeprefix("\n")


def merge(data, body):
    clean = strip_block(data)
    if not body:
        return clean
    if clean and not clean.endswith("\n"):
        clean += "\n"
    return clean + BEGIN + "\n" + body.rstrip() + "\n" + END + "\n"


def desired_config(c, uninstall=False):
    conf = (BASE / "configuration.py").read_text()
    req = BASE / "local_requirements.txt"
    if not req.exists():
        req = CURRENT / "local_requirements.txt"
    old = req.read_text() if req.exists() else ""
    if uninstall:
        original = strip_block(old)
        if (
            "netbox-topology-views==" in old
            and "netbox-topology-views" not in original.lower().replace("_", "-")
        ):
            original = (
                original.rstrip()
                + "\n"
                + "==".join(MATRIX["plugins"]["netbox_topology_views"])
                + "\n"
            )
        clean = strip_block(conf)
        if "netbox_topology_views" not in clean and "netbox_topology_views" in conf:
            clean += '\nPLUGINS = list(dict.fromkeys([*globals().get("PLUGINS", []), "netbox_topology_views"]))\n'
        return [clean, original]
    extra = selected(c)
    declared = strip_block(old)
    missing = []
    for name in ["netbox_topology_views", *extra]:
        package, version = MATRIX["plugins"][name]
        lines = [l.split("#", 1)[0].strip() for l in declared.splitlines()]
        existing = [
            s
            for s in lines
            if re.split(r"[^a-zA-Z0-9._-]", s)[0].lower().replace("_", "-") == package
        ]
        require(
            not existing
            or all(
                re.sub(r"\s", "", v).lower().replace("_", "-") == package + "==" + version
                for v in existing
            ),
            f"Épinglage existant divergent pour {package}",
        )
        if not existing:
            missing.append(package + "==" + version)
    body = (
        'PLUGINS = list(dict.fromkeys([*globals().get("PLUGINS", []), *'
        + repr(
            extra
            if "netbox_topology_views" in strip_block(conf)
            else ["netbox_topology_views", *extra]
        )
        + "]))\n"
    )
    if c["proxbox"]:
        body += 'PLUGINS_CONFIG = dict(globals().get("PLUGINS_CONFIG", {}))\nPLUGINS_CONFIG["netbox_proxbox"] = {**PLUGINS_CONFIG.get("netbox_proxbox", {}), "automatic_background_tasks": False, "sync_node_interfaces": False}\n'
    if c["discovery_enabled"]:
        body += 'import json as _nb_json\nfrom pathlib import Path as _NBPath\nPLUGINS_CONFIG = dict(globals().get("PLUGINS_CONFIG", {}))\nPLUGINS_CONFIG["netbox_diode_plugin"] = {**PLUGINS_CONFIG.get("netbox_diode_plugin", {}), **_nb_json.loads(_NBPath("/etc/netbox-deploy/integrations-diode.json").read_text())}\n'
    return [merge(conf, body), merge(old, "\n".join(missing))]


def space(c):
    require(
        (os.cpu_count() or 0) >= 2
        and int(Path("/proc/meminfo").read_text().split()[1]) >= c["min_ram_gib"] * 1024**2,
        "Mémoire ou CPU insuffisants",
    )
    for p in (CURRENT, Path("/var/lib/postgresql"), Path("/var/backups"), Path("/var/lib")):
        usage = shutil.disk_usage(p)
        require(
            usage.free >= c["min_free_gib"] * 1024**3 and usage.used / usage.total < 0.85,
            f"Espace insuffisant sur {p}",
        )


def inspect_plugins(c, expected=(), rel=CURRENT):
    previous = os.environ.get("NB_RELEASE")
    os.environ["NB_RELEASE"] = str(rel)
    try:
        result = ep.worker("plugins")
    finally:
        if previous is None:
            os.environ.pop("NB_RELEASE", None)
        else:
            os.environ["NB_RELEASE"] = previous
    required = {*expected, *result["enabled"]}
    if expected:
        required.add("netbox_topology_views")
    require(required <= set(result["loaded"]), "Plugin déclaré absent du registre Django")
    require(
        result["version"] == read_version(rel), "Version Django différente de .deployed-version"
    )
    for key in required & MATRIX["plugins"].keys():
        require(
            result["versions"][key] == MATRIX["plugins"][key][1], f"Version de {key} non qualifiée"
        )
    return set(result["enabled"])


def check_stack():
    pg = int(pg_admin("SHOW server_version_num"))
    redis = execute("redis-cli", "-h", "127.0.0.1", "INFO", "server").decode()
    rv = re.search(r"^redis_version:([0-9.]+)", redis, re.M)
    require(
        pg >= 150000 and rv and int(rv[1].split(".")[0]) >= 6, "PostgreSQL 15+ et Redis 6+ requis"
    )
    return {"postgresql": pg, "redis": rv[1], "python": sys.version.split()[0]}


def check(c, remove=False, online=True):
    require(
        'VERSION_ID="13"' in Path("/etc/os-release").read_text()
        and Path("/run/systemd/system").is_dir()
        and sys.version_info[:2] == (3, 13),
        "Debian 13, systemd et Python 3.13 requis",
    )
    for calendar in ("maintenance", "update"):
        execute("systemd-analyze", "calendar", c["timers"][calendar])
    for tool in (
        "psql",
        "pg_dump",
        "pg_restore",
        "runuser",
        "nginx",
        "git",
        "curl",
        "openssl",
        "tar",
        "redis-cli",
        "flock",
        "ip",
        "nsenter",
    ):
        require(shutil.which(tool), f"Prérequis absent : {tool}")
    require(
        CURRENT.is_symlink()
        and CURRENT.resolve().parent == RELEASES
        and (CURRENT / "netbox/netbox/configuration.py").resolve() == BASE / "configuration.py",
        "Arborescence netbox-managed ou configuration non reconnue",
    )
    require(
        Path("/usr/local/sbin/netbox-deploy").is_file() and all(active(s) for s in NB),
        "Services natifs ou netbox-deploy absents",
    )
    require(not GATE.exists(), "Reprise du déploiement natif nécessaire")
    require(
        all(active(u) for u in ("nginx", "postgresql", "redis-server")),
        "Service natif de base inactif",
    )
    require(web(c), "Gunicorn ne répond pas avec le Host de site.env")
    public_https(c)
    require(not PERMIT.exists(), "Autorisation de démarrage orpheline")
    require(
        user("netbox", "psql", "-XAt", "-d", "netbox", "-c", "SELECT 1").strip() == b"1",
        "PostgreSQL inaccessible",
    )
    require(
        execute("redis-cli", "-h", "127.0.0.1", "ping").strip() == b"PONG", "Redis inaccessible"
    )
    space(c)
    check_stack()
    version = read_version()
    existing = inspect_plugins(c)
    require(
        not ((existing & {"netbox_proxbox", "netbox_diode_plugin"}) - set(selected(c))),
        "Désinstallation explicite requise pour retirer un module",
    )
    if not (ETC / "installed.json").exists():
        require(
            not (existing & set(selected(c))),
            "Extension préexistante non gérée, adoption automatique refusée",
        )
    if remove:
        return version, existing
    if c["discovery_enabled"]:
        ep.worker(
            "diode-identity",
            {"managed": "netbox_diode_plugin" in existing or (ETC / "disabled").exists()},
        )
    desired_config(c)
    require(Path(c["trust_file"]).is_file(), "Magasin de confiance absent")
    if c["proxbox"]:
        ep.worker("operator", {"operator": c["operator"]})
        require(secure(c["pve_secret_file"]), "Jeton Proxmox absent")
        address(c["pve_host"])
        tls_test(c["pve_host"], 8006, c["trust_file"], pve=c)
    if c["discovery_enabled"]:
        from render import policies

        policies(c)
        d = c["discovery"]
        if d["ssh"] or d["snmp"]:
            secret_data = json.loads(secure(d["credentials_file"]))
            for keys in (
                (["snmp_user", "snmp_auth", "snmp_priv"] if d["snmp"] else []),
                (["ssh_user", "ssh_password"] if d["ssh"] else []),
            ):
                require(
                    all(secret_data.get(k) for k in keys), "Identifiants de découverte incomplets"
                )
        if d["ssh"]:
            require(
                Path(d["known_hosts_file"]).is_file() and shutil.which("ssh-keygen"),
                "Clés SSH de confiance ou ssh-keygen absents",
            )
        net = ipaddress.IPv4Network(c["bridge_subnet"])
        routes = json.loads(execute("ip", "-j", "-4", "route", "show"))
        for route in routes:
            dest = route.get("dst", "default")
            if dest == "default" or route.get("dev") == "nb-inventory":
                continue
            require(
                not ipaddress.IPv4Network(dest, strict=False).overlaps(net),
                "Collision du réseau Docker avec le routage local",
            )
    if not remove and online:
        dependencies = ["pypi.org", "files.pythonhosted.org", "github.com"]
        if c["discovery_enabled"]:
            dependencies += ["raw.githubusercontent.com", "registry-1.docker.io", "auth.docker.io"]
        if c["discovery_enabled"] and not shutil.which("docker"):
            dependencies.append("download.docker.com")
        for dep in dependencies:
            tls_test(dep, 443, "/etc/ssl/certs/ca-certificates.crt", 0)
    log(f"NetBox {version}, extensions chargées : " + ", ".join(sorted(existing)))
    return version, existing


def tls_test(hostname, port, ca, days=14, pve=None):
    try:
        ctx = (
            pve_tls.context(pve, hostname, port)
            if pve
            else ssl.create_default_context(cafile=str(ca))
        )
        peer = pve_tls.negotiate(hostname, port, ctx)
        remaining = int((ssl.cert_time_to_seconds(peer["notAfter"]) - time.time()) // 86400)
        if pve and pve.get("pve_tls") == "legacy-ca":
            log(
                "PVE : compatibilité X.509 92 utilisée"
                if not ctx.verify_flags & ssl.VERIFY_X509_STRICT
                else "PVE : exception désormais inutile, repasser à strict après vérification"
            )
        require(remaining >= days, f"Expiration TLS sous {days} jours pour {hostname}")
        return remaining
    except OSError as err:
        raise Failure(pve_tls.transport_error(err)) from None


def wait_for(name, fn, deadline=180):
    stop = time.monotonic() + deadline
    last = ""
    while True:
        try:
            if fn():
                return
        except (Failure, OSError) as exc:
            last = str(exc) if isinstance(exc, Failure) else type(exc).__name__
        if time.monotonic() >= stop:
            raise Failure(f"Délai dépassé pour {name} {last}")
        time.sleep(3)


def web(c):
    return (
        all(active(u) for u in NB)
        and execute(
            "curl",
            "-sS",
            "--max-time",
            "7",
            "-o",
            "/dev/null",
            "-w",
            "%{http_code}",
            "-H",
            "Host: " + c["netbox_host"],
            "-H",
            "X-Forwarded-Proto: https",
            "http://127.0.0.1:8001/login/",
        ).strip()
        == b"200"
    )


def digest_file(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def content_id(c, v):
    paths = [
        p
        for d in ("lib", "templates", "locks", "systemd", "bin")
        for p in (ROOT / d).rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    ]
    paths.extend([Path(c["trust_file"]), BASE / "site.env"])
    paths.extend(p for p in (ETC / "certificates").rglob("*") if p.is_file())
    if c["proxbox"]:
        paths.append(Path(c["pve_secret_file"]))
        if c.get("pve_tls") == "legacy-ca":
            paths.append(Path(c["pve_ca_file"]))
    if c["discovery_enabled"]:
        d = c["discovery"]
        if d["ssh"] or d["snmp"]:
            paths.append(Path(d["credentials_file"]))
        if d["ssh"]:
            paths.append(Path(d["known_hosts_file"]))
    # Les associations sont relues à chaque plan et liées à son empreinte.
    return digest(
        [
            v,
            {
                k: value
                for k, value in c.items()
                if k
                not in (
                    "guests",
                    "vrfs",
                    "nodes",
                    "sync",
                    "timers",
                    "sdn",
                    "cluster_name",
                    "netbox_cluster_id",
                    "expected_nodes",
                )
            },
            desired_config(c),
            [
                (str(p.relative_to(ROOT) if p.is_relative_to(ROOT) else p), digest_file(p))
                for p in sorted(paths)
            ],
        ]
    )


def install_docker():
    if not shutil.which("docker"):
        log("Installation du moteur et de Compose via le dépôt APT signé")
        execute("apt-get", "update")
        execute("apt-get", "install", "-y", "--no-install-recommends", "ca-certificates", "gpg")
        keys = Path("/etc/apt/keyrings")
        keys.mkdir(mode=0o755, exist_ok=True)
        key = execute(
            "curl", "-fsS", "--max-time", "30", "https://download.docker.com/linux/debian/gpg"
        )
        with tempfile.TemporaryDirectory() as home:
            fp = (
                execute(
                    "gpg", "--homedir", home, "--batch", "--with-colons", "--show-keys", stdin=key
                )
                .decode()
                .splitlines()
            )
        require(
            next(l.split(":")[9] for l in fp if l.startswith("fpr:"))
            == "9DC858229FC7DD38854AE2D88D81803C0EBFCD88"
            and sum(l.startswith("pub:") for l in fp) == 1,
            "Empreinte de signature Docker inattendue",
        )
        atomic(keys / "netbox-inventory.asc", key, 0o644)
        atomic(
            "/etc/apt/sources.list.d/netbox-inventory.sources",
            "Types: deb\nURIs: https://download.docker.com/linux/debian\nSuites: trixie\nComponents: stable\nSigned-By: /etc/apt/keyrings/netbox-inventory.asc\n",
            0o644,
        )
        execute("apt-get", "update")
        execute(
            "apt-get",
            "install",
            "-y",
            "--no-remove",
            "--no-install-recommends",
            *[name + "=" + v for name, v in MATRIX["docker"].items()],
        )
        ctl("enable", "--now", "docker.service")
    elif subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
        package = "docker-compose-plugin=" + MATRIX["docker"]["docker-compose-plugin"]
        execute("apt-get", "install", "-y", "--no-remove", "--no-install-recommends", package)
    version = execute("docker", "version", "--format", "{{.Server.Version}}").decode()
    compose = execute("docker", "compose", "version", "--short").decode()
    require(
        tuple(map(int, version.split(".")[:2])) >= (28, 0)
        and tuple(map(int, compose.lstrip("v").split(".")[:2])) >= (2, 26),
        "Docker >=28 et Compose >=2.26 requis, moteur existant conservé",
    )
    log("Version moteur " + version.strip() + " et Compose " + compose.strip())


def docker_bridge(c):
    name = "netbox-inventory-uplink"
    sub = c["bridge_subnet"]
    names = execute("docker", "network", "ls", "--format", "{{.Name}}").decode().splitlines()
    if name not in names:
        pool = str(list(ipaddress.IPv4Network(sub).subnets())[1])
        execute(
            "docker",
            "network",
            "create",
            "--ip-range",
            pool,
            "--label",
            "managed-by=netbox-integrations",
            "--driver",
            "bridge",
            "--subnet",
            sub,
            "--gateway",
            str(ipaddress.IPv4Network(sub)[1]),
            "-o",
            "com.docker.network.bridge.name=nb-inventory",
            name,
        )
    current = json.loads(execute("docker", "network", "inspect", name))[0]
    require(
        (current["Labels"] or {}).get("managed-by") == "netbox-integrations"
        and current["IPAM"]["Config"][0]["Subnet"] == sub
        and current["Options"].get("com.docker.network.bridge.name") == "nb-inventory",
        "Réseau Docker homonyme divergent",
    )


def env_build(path, lock, local=None):
    """Répertoire définitif immuable, dépendances vérifiées par empreinte. Jamais de pip root."""
    path.mkdir(mode=0o755, exist_ok=True)
    require(not path.is_symlink(), "Environnement symbolique refusé")
    execute("chown", "netbox:netbox", path)
    args = [
        "env",
        "HOME=/var/lib/netbox-managed",
        "PIP_NO_CACHE_DIR=1",
        "PIP_DISABLE_PIP_VERSION_CHECK=1",
        "PIP_NO_INPUT=1",
    ]
    user("netbox", *args, "/usr/bin/python3", "-m", "venv", path)
    pip = [*args, path / "bin/python", "-m", "pip"]
    user("netbox", *pip, "install", "--require-hashes", "-r", lock)
    if local and local.stat().st_size:
        # Les dépendances locales demeurent épinglées sous les contraintes NetBox.
        user("netbox", *pip, "install", "-c", path.parent / "core-constraints.txt", "-r", local)
    user("netbox", *pip, "check")
    execute("chown", "-hR", "root:root", path)
    execute("chmod", "-R", "a+rX,go-w", path)
    verify_pins(path, lock)


def verify_pins(path, lock):
    pins = {
        k.lower().replace("_", "-"): v
        for k, v in re.findall(r"^([a-zA-Z0-9._-]+)==([^\\\s]+)", lock.read_text(), re.M)
    }
    actual = {
        x["name"].lower().replace("_", "-"): x["version"]
        for x in json.loads(
            user(
                "netbox",
                path / "bin/python",
                "-m",
                "pip",
                "list",
                "--disable-pip-version-check",
                "--format",
                "json",
            )
        )
    }
    require(
        all(actual.get(k) == v for k, v in pins.items()),
        "Les dépendances locales ont modifié le verrou de versions",
    )


def check_static(rel):
    static = rel / "netbox/static"
    for relative in ("netbox.css", "netbox.js", "netbox_topology_views/img/router.svg"):
        path = static / relative
        require(path.is_file() and path.stat().st_size, f"Fichier statique manquant : {relative}")
        user("www-data", "/usr/bin/test", "-r", path)


def core_lock(version):
    return ROOT / ("locks/netbox-" + MATRIX["netbox"][version].get("lock", version) + "-py313.txt")


def filtered_lock(c, v, remove):
    # Le verrou couvre les deux couples. Écarter les distributions des plugins non sélectionnés.
    skip = {
        MATRIX["plugins"][k][0]
        for k in ("netbox_proxbox", "netbox_diode_plugin")
        if remove or k not in selected(c)
    }
    keep = True
    lines = []
    for line in core_lock(v).read_text().splitlines(True):
        if line and line[0].isalnum():
            keep = line.split("==")[0] not in skip
        if keep:
            lines.append(line)
    return "".join(lines)


def prepare(c, v, existing, remove=False):
    version = read_version()
    require(
        v in MATRIX["netbox"]
        and tuple(map(int, v.split("."))) >= tuple(map(int, version.split("."))),
        "Mise à jour incompatible ou rétrogradation",
    )
    candidate = Path(tempfile.mkdtemp(prefix="v" + v + "-inventory-", dir=RELEASES))
    candidate.chmod(0o755)
    log("Préparation isolée " + candidate.name)
    if v == version:
        with tempfile.TemporaryFile() as f:
            execute(
                "tar",
                "-C",
                CURRENT.resolve(),
                "--exclude=./venv",
                "--exclude=./netbox/static",
                "--exclude=./netbox/netbox/configuration.py",
                "--exclude=./local_requirements.txt",
                "-cf",
                "-",
                ".",
                stdout=f,
            )
            f.seek(0)
            subprocess.run(["tar", "-C", candidate, "-xf", "-"], stdin=f, check=True)
    else:
        with tempfile.TemporaryDirectory() as d:
            execute("git", "init", "-q", d)
            execute(
                "git",
                "-C",
                d,
                "fetch",
                "--no-tags",
                "--depth=1",
                "https://github.com/netbox-community/netbox.git",
                "refs/tags/v" + v,
            )
            require(
                execute("git", "-C", d, "rev-parse", "FETCH_HEAD^{commit}").decode().strip()
                == MATRIX["netbox"][v]["commit"],
                "Tag NetBox modifié",
            )
            execute("git", "-C", d, "checkout", "--detach", "FETCH_HEAD")
            shutil.copytree(
                d,
                candidate,
                ignore=shutil.ignore_patterns(".git"),
                dirs_exist_ok=True,
                symlinks=True,
            )
    execute("chmod", "-R", "a+rX,go-w", candidate)
    check_version(candidate, v)
    atomic(candidate / ".deployed-version", "v" + v + "\n", 0o644)
    gid = grp.getgrnam("netbox").gr_gid
    conf, req = desired_config(c, remove)
    atomic(candidate / "netbox/netbox/configuration.py", conf, 0o640, gid)
    atomic(candidate / "local_requirements.txt", req, 0o640, gid)
    constraints = re.sub(
        r"^([a-zA-Z0-9._-]+)\[[^]]+\]",
        r"\1",
        (candidate / "requirements.txt").read_text(),
        flags=re.M,
    )
    atomic(candidate / "core-constraints.txt", constraints, 0o644)
    atomic(candidate / "integrations.lock", filtered_lock(c, v, remove), 0o644)
    env_build(
        candidate / "venv", candidate / "integrations.lock", candidate / "local_requirements.txt"
    )
    required = existing - set(selected(c)) if remove else existing | set(selected(c))
    inspect_plugins(c, required, candidate)
    manage(candidate, "check")
    static = candidate / "netbox/static"
    static.mkdir(mode=0o755, exist_ok=True)
    execute("chown", "netbox:netbox", static)
    if v != version:
        (candidate / ".cache").mkdir(exist_ok=True)
        execute("chown", "netbox:netbox", candidate / "netbox/project-static", candidate / ".cache")
        user(
            "netbox",
            "env",
            "HOME=/var/lib/netbox-managed",
            candidate / "venv/bin/zensical",
            "build",
            cwd=candidate,
        )
    manage(candidate, "collectstatic", "--no-input")
    execute("chown", "-hR", "root:root", candidate)
    # Le lanceur protège les secrets par umask 077. Seul l'arbre de publication
    # doit être lisible par le worker Nginx après restitution à root.
    execute("chmod", "-R", "a+rX,go-w", static)
    check_static(candidate)
    return candidate


def units():
    for src in (ROOT / "systemd").glob("netbox-integrations-*"):
        yield UNITS / src.name, src
    for name in ("web", "worker", "update", "maintenance"):
        suffix = "trust" if name in ("web", "worker") else name
        yield (
            UNITS / f"netbox-managed-{name}.service.d/60-integrations.conf",
            ROOT / f"systemd/managed-{suffix}.conf",
        )


def set_units(c, remove=False):
    for dst, src in units():
        if remove:
            dst.unlink(missing_ok=True)
        else:
            dst.parent.mkdir(mode=0o755, exist_ok=True)
            atomic(dst, src.read_bytes(), 0o644)
    for name, enabled in (("proxbox", c["proxbox"]), ("discovery", c["discovery_enabled"])):
        dst = ETC / ("active-" + name)
        if remove or not enabled:
            dst.unlink(missing_ok=True)
        else:
            atomic(dst, "1\n")
    ctl("daemon-reload")


def installed_services():
    if not any((ETC / flag).is_file() for flag in ("active-proxbox", "active-discovery")):
        return []
    return [
        PREFIX + name
        for name, flag in [
            ("gateway", STACK / "gateway.conf"),
            ("api", ETC / "active-proxbox"),
            ("diode", ETC / "active-discovery"),
        ]
        if flag.is_file()
    ]


def pg_admin(statement):
    return (
        user("postgres", "psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-d", "postgres", "-c", statement)
        .decode()
        .strip()
    )


def stop_apps():
    for unit in reversed(installed_services()):
        if active(unit):
            ctl("stop", unit)
    if (ETC / "active-discovery").is_file() and (STACK / "compose.json").exists():
        execute(*COMPOSE, "--profile", "discovery", "stop", "-t", "60")
    ctl("stop", *NB)


def resume(c):
    atomic(PERMIT, "", 0o644)
    ctl("start", *NB)
    wait_for("Gunicorn et worker", lambda: web(c))
    for unit in installed_services():
        ctl("start", unit)


def close_gate():
    if TX.exists():
        atomic(TX, canonical({"state": "committed"}))
    PERMIT.unlink(missing_ok=True)
    GATE.unlink(missing_ok=True)
    TX.unlink(missing_ok=True)


def backup_paths():
    return [
        BASE,
        ETC,
        DATA,
        Path("/etc/netbox-tls"),
        Path("/etc/nginx/sites-available/netbox-managed"),
        DB / "media",
        DB / "reports",
        DB / "scripts",
        *[dst for dst, _ in units()],
        *timing.overrides(base=UNITS),
    ]


def cold_backup(c):
    require(not GATE.exists() and not TX.exists(), "Opération précédente à reprendre")
    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix=".partial-", dir=BACKUPS))
    final = BACKUPS / (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + folder.name[-8:]
    )
    log("Gel des écritures et sauvegarde à froid " + final.name)
    atomic(TX, canonical({"state": "freezing", "backup": str(final)}))
    atomic(GATE, "netbox-integrations " + str(final) + "\n", 0o644)
    stop_apps()
    with (folder / "netbox.dump").open("wb") as f:
        user(
            "postgres", "pg_dump", "--format=custom", "--lock-wait-timeout=30s", "netbox", stdout=f
        )
    execute("pg_restore", "--list", folder / "netbox.dump")
    paths = [str(p.relative_to("/")) for p in backup_paths() if p.exists()]
    execute("tar", "-C", "/", "--numeric-owner", "-czf", folder / "files.tgz", *paths)
    execute("tar", "-tzf", folder / "files.tgz")
    code = (
        json.loads(secure(ETC / "installed.json")).get("code")
        if (ETC / "installed.json").exists()
        else None
    )
    info = {
        "code": code,
        "current": str(CURRENT.resolve()),
        "api": str((APP / "api").resolve()) if (APP / "api").is_symlink() else None,
        "paths": paths,
        "enabled": (ETC / "installed.json").exists(),
    }
    atomic(folder / "state.json", canonical(info))
    atomic(
        folder / "checksums.json",
        canonical({a: digest_file(folder / a) for a in ("netbox.dump", "files.tgz", "state.json")}),
    )
    folder.rename(final)
    atomic(TX, canonical({"state": "frozen", "backup": str(final)}))
    return final


def verify_backup(folder):
    require(
        folder.parent == BACKUPS
        and folder.is_dir()
        and not folder.is_symlink()
        and re.fullmatch(r"\d{8}T\d{6}Z-[a-zA-Z0-9_-]{8}", folder.name),
        "Identifiant de sauvegarde invalide",
    )
    meta = json.loads(secure(folder / "checksums.json"))
    require(
        set(meta) == {"netbox.dump", "files.tgz", "state.json"}
        and all(digest_file(folder / name) == h for name, h in meta.items()),
        "Archive altérée",
    )
    info = json.loads(secure(folder / "state.json"))
    require(
        Path(info["current"]).parent == RELEASES
        and (Path(info["current"]) / "venv/bin/python").is_file(),
        "Version précédente absente",
    )
    if info.get("code"):
        path = Path(info["code"])
        require(
            path.parent == APP / "releases" and (path / "bin/netbox-integrations").is_file(),
            "Version du gestionnaire absente",
        )
    if info.get("api"):
        require(
            (Path(info["api"]) / "bin/python").is_file(), "Environnement Proxbox précédent absent"
        )
    return info


def restore(folder, sql=True):
    info = verify_backup(folder)
    log("Restauration isolée de " + folder.name)
    if not GATE.exists():
        atomic(GATE, "netbox-integrations " + str(folder) + "\n", 0o644)
    atomic(TX, canonical({"state": "restoring" if sql else "files", "backup": str(folder)}))
    PERMIT.unlink(missing_ok=True)
    stop_apps()
    suffix = os.urandom(6).hex()
    new = "nb_restore_" + suffix
    failed = "nb_failed_" + suffix
    if sql:
        user("postgres", "createdb", "-O", "netbox", new)
        with (folder / "netbox.dump").open("rb") as f:
            subprocess.run(
                ["runuser", "-u", "postgres", "--", "pg_restore", "--exit-on-error", "-d", new],
                stdin=f,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
            )
        pg_admin(f"REVOKE CONNECT ON DATABASE {new} FROM PUBLIC")
        require(
            int(
                user(
                    "postgres",
                    "psql",
                    "-XAt",
                    "-d",
                    new,
                    "-c",
                    "SELECT count(*) FROM django_migrations",
                )
            )
            > 0,
            "Base restaurée incomplète",
        )
    if (ETC / "active-discovery").exists() and (STACK / "compose.json").is_file():
        execute(*COMPOSE, "--profile", "discovery", "down")
    if (UNITS / (PREFIX + "sync.timer")).exists():
        ctl("disable", "--now", PREFIX + "sync.timer")
    if (UNITS / (PREFIX + "health.timer")).is_file():
        ctl("disable", "--now", PREFIX + "health.timer", *installed_services())
    # Les fichiers originaux sont conservés à côté pour permettre un examen ultérieur.
    for p in backup_paths():
        if p.exists() or p.is_symlink():
            p.rename(p.with_name(p.name + ".failed-" + suffix))
    execute("tar", "-C", "/", "--numeric-owner", "-xzf", folder / "files.tgz")
    if sql:
        pg_admin(
            f"BEGIN; ALTER DATABASE netbox RENAME TO {failed}; ALTER DATABASE {new} RENAME TO netbox; COMMIT"
        )
        log("Ancienne base mise en quarantaine " + failed)
    write_link(CURRENT, info["current"])
    if info.get("code"):
        write_link(APP / "current", info["code"])
    if info["api"]:
        write_link(APP / "api", info["api"])
    else:
        (APP / "api").unlink(missing_ok=True)
    ctl("daemon-reload")
    execute("nginx", "-t")
    ctl("reload", "nginx")
    if info["enabled"]:
        ctl("enable", PREFIX + "health.timer", *installed_services())
    c = load_config()
    release_info.restore_locks(MATRIX["netbox"])
    if info["enabled"]:
        previous = json.loads(secure(ETC / "installed.json"))["modules"]
        c["proxbox"] = "netbox_proxbox" in previous
        c["discovery_enabled"] = "netbox_diode_plugin" in previous
    resume(c)
    inspect_plugins(c, selected(c) if info["enabled"] else [])
    if info["enabled"]:
        wait_for("restauration", lambda: local_health(c) is None, 240)
        ctl("start", PREFIX + "health.timer")
        if (ETC / "sync.approved").exists():
            ctl("enable", "--now", PREFIX + "sync.timer")
    close_gate()


def recover():
    record = json.loads(secure(TX))
    require(
        not GATE.exists() or GATE.read_text().startswith("netbox-integrations "),
        "Marqueur natif indépendant, reprise manuelle obligatoire",
    )
    if record["state"] == "components":
        components.rollback(sys.modules[__name__], record)
    elif record["state"] == "committed":
        close_gate()
    elif record["state"] == "freezing":
        resume(load_config())
        close_gate()
    elif record["state"] == "files":
        restore(Path(record["backup"]), sql=False)
    else:
        restore(Path(record["backup"]))


def diode_sources():
    spec = json.loads((ROOT / "locks/diode.json").read_text())
    local = STACK / "sources"
    local.mkdir(mode=0o700, exist_ok=True)
    for name, pin in spec["files"].items():
        target = local / Path(name).name
        if target.exists() and digest_file(target) == pin:
            continue
        url = f"https://raw.githubusercontent.com/netboxlabs/diode/{spec['commit']}/diode-server/docker/{name}"
        raw = execute("curl", "-fsS", "--proto", "=https", "--max-time", "60", "--retry", "2", url)
        require(hashlib.sha256(raw).hexdigest() == pin, "Empreinte de source Diode divergente")
        atomic(target, raw)


def oauth(s, client, key, scope):
    token = request(
        "https://localhost:18443/diode/auth/token",
        "POST",
        {
            "client_id": client,
            "client_secret": s[key],
            "grant_type": "client_credentials",
            "scope": scope,
        },
        ca=ep.TRUST,
        form=True,
    )
    require(bool(token.get("access_token")), "Réponse OAuth2 sans jeton")
    return token["access_token"]


def diode_health(c, s, report=False):
    live = execute(*COMPOSE, "ps", "--services", "--status", "running").decode().splitlines()
    require(
        {
            "ingress-nginx",
            "diode-reconciler",
            "diode-ingester",
            "diode-auth",
            "postgres",
            "redis",
            "hydra",
        }
        <= set(live),
        "Service Diode absent",
    )
    reconcile = execute(*COMPOSE, "ps", "-q", "diode-reconciler").decode().strip()
    meta = json.loads(execute("docker", "inspect", reconcile))[0]
    require(
        "AUTO_APPLY_CHANGESETS=false" in meta["Config"]["Env"],
        "Application automatique Diode active ou inconnue",
    )
    # Les secrets restent sur stdin. Le test part du véritable espace réseau du réconciliateur.
    token = oauth(s, "diode-to-netbox", "diode_to_netbox", "netbox:read netbox:write")
    address = str(ipaddress.IPv4Network(c["bridge_subnet"])[1])
    payload = canonical({"token": token, "gateway": address}).encode()
    execute(
        "nsenter",
        "-t",
        str(meta["State"]["Pid"]),
        "-n",
        "--",
        "/usr/bin/python3",
        ROOT / "lib/relay_probe.py",
        stdin=payload,
        timeout=25,
    )
    oauth(s, "inventory-orb", "orb", "diode:ingest")
    access = oauth(s, "netbox-to-diode", "netbox_to_diode", "diode:read diode:write")
    reply = user(
        "netbox",
        CURRENT / "venv/bin/python",
        ROOT / "lib/diode_read.py",
        stdin=canonical({"token": access, "cert": ep.TRUST.read_text(), "report": report}).encode(),
        timeout=300,
    )
    return json.loads(reply)


def backend_key_check():
    # Le jeton v2 n'a pas accès à la clé du plugin (W107). La clé propre au
    # backend doit être stable et lisible sous l'identité de son unité.
    path = DATA / "backend/encryption.key"
    info = path.lstat()
    require(
        stat.S_ISREG(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o640
        and info.st_uid == 0
        and info.st_gid == grp.getgrnam("proxbox-inventory").gr_gid
        and path.read_text() == json.loads(secure(ETC / "secrets.json"))["fernet"],
        "Clé locale Proxbox divergente ou droits incorrects (W107)",
    )
    user("proxbox-inventory", "/usr/bin/test", "-r", path)


def local_health(c):
    wait_for("accès Web natif", lambda: web(c))
    wait_for("enregistrement du worker RQ", lambda: ep.worker("rq")["ready"], 90)
    inspect_plugins(c, selected(c))
    check_static(CURRENT)
    require(active(PREFIX + "gateway"), "Passerelle inactive")
    if c["proxbox"]:
        backend_key_check()
        user(
            "proxbox-inventory",
            APP / "api/bin/python",
            "-EsB",
            ROOT / "lib/backend.py",
            "--verify-sdk",
        )
        wait_for(
            "Proxbox HTTPS",
            lambda: request(ep.API + "/health", ca=ep.TRUST).get("status") == "ready",
        )
        tls_test("localhost", 19443, ep.TRUST)
        boot = (
            ep.backend(json.loads(secure(ETC / "secrets.json")), "/extras/bootstrap-status")
            if (ETC / "fast.approved").is_file()
            else None
        )
        if boot is not None:
            require(
                boot["skipped"] and boot["reason"] == "ensure_netbox_objects=false",
                "Bootstrap Proxbox actif ou incohérent",
            )
        tls_test("localhost", 18800, ep.TRUST)
    if c["discovery_enabled"]:
        tls_test("localhost", 18443, ep.TRUST)
        diode_health(c, json.loads(secure(ETC / "secrets.json")))
    log("Chargement Django et contrôles locaux réussis")


def public_https(c):
    name = c["netbox_host"]
    cert = Path("/etc/netbox-tls/fullchain.pem")
    ctx = ssl.create_default_context(cafile=c["trust_file"])
    ctx.load_verify_locations(cafile=str(cert))
    # Vérifier le certificat réellement servi, le Host et le filtrage public, sans exception réseau.
    import http.client

    with (
        socket.create_connection(("127.0.0.1", 443), 8) as stream,
        ctx.wrap_socket(stream, server_hostname=name) as sock,
    ):
        require(
            sock.getpeercert(binary_form=True)
            == ssl.PEM_cert_to_DER_cert(
                cert.read_text().split("-----END CERTIFICATE-----")[0] + "-----END CERTIFICATE-----"
            ),
            "Certificat chargé par Nginx divergent",
        )
        sock.sendall(f"GET /login/ HTTP/1.1\r\nHost: {name}\r\nConnection: close\r\n\r\n".encode())
        resp = http.client.HTTPResponse(sock)
        resp.begin()
        allowed = [
            ln.split("=", 1)[1].strip('"')
            for ln in (BASE / "site.env").read_text().splitlines()
            if ln.startswith("ADMIN_CIDRS=")
        ]
        permitted = any(
            ipaddress.ip_address("127.0.0.1") in ipaddress.ip_network(n, strict=False)
            for x in allowed
            for n in x.split()
        )
        expected = (503 if GATE.exists() else 200) if permitted else 403
        require(
            resp.status == expected, f"Filtre Nginx public HTTP {resp.status}, attendu {expected}"
        )
        log(
            "Nginx public, Host et certificat conformes. HTTP "
            + str(resp.status)
            + " depuis la boucle locale"
        )


def health(c):
    space(c)
    local_health(c)
    public_https(c)
    execute(
        "openssl", "x509", "-noout", "-checkend", "1209600", "-in", "/etc/netbox-tls/fullchain.pem"
    )
    if c["proxbox"]:
        require((ETC / "targets.approved.json").exists(), "Approbation administrateur attendue")
        tls_test(c["pve_host"], 8006, c["trust_file"], pve=c)
        result = ep.health(c, json.loads(secure(ETC / "secrets.json")))
        log("Proxbox / " + canonical(result))
    if c["discovery_enabled"]:
        for name in ("hydra", "edge", "gateway", "ca"):
            execute(
                "openssl",
                "x509",
                "-in",
                ETC / "tls" / name / "cert",
                "-noout",
                "-checkend",
                "1209600",
            )
        log("OAuth2, lecture gRPC et relais HTTPS Diode vérifiés. Découverte sur demande.")
    log("Sondes applicatives réussies")


def check_updates(c, save=False):
    report = {}
    for pkg, version in [*MATRIX["plugins"].values(), *MATRIX["backend"].items()]:
        published = request("https://pypi.org/pypi/" + pkg + "/json", timeout=30, public=True)[
            "info"
        ]["version"]
        report[pkg] = [version, published]
    for key, repo, tag in [
        ("netbox", "netbox-community/netbox", "v" + read_version()),
        ("hydra", "ory/hydra", "v26.2.0"),
        ("orb", "netboxlabs/orb-agent", "v2.18.0"),
        ("diode", "netboxlabs/diode", "diode-ingester/v2.4.2"),
    ]:
        values = request(
            "https://api.github.com/repos/" + repo + "/tags?per_page=100", timeout=30, public=True
        )
        prefix = tag.split("v")[0] + "v"
        versions = [
            v["name"]
            for v in values
            if re.fullmatch(re.escape(prefix) + r"\d+\.\d+\.\d+", v["name"])
        ]
        require(versions, "Aucune version stable identifiable pour " + key)
        if key == "netbox" and c.get("adaptive_patches", True):
            patches = [
                t[1:]
                for t in versions
                if t.startswith("v" + read_version().rsplit(".", 1)[0] + ".")
            ]
            if patches:
                best = max(patches, key=lambda t: tuple(map(int, t.split("."))))
                if not release_info.qualify(MATRIX["netbox"], best, read_version(), save):
                    log(f"NetBox {best} nécessite un autre verrou, version conservée")
        report[key] = [
            tag,
            max(versions, key=lambda t: tuple(map(int, t[len(prefix) :].split(".")))),
        ]
    for key, values in release_info.packages().items():
        if values.get("installed", "(none)") != "(none)":
            report[key] = [values["installed"], values.get("candidate", "inconnue")]
    if save and DATA.is_dir():
        atomic(DATA / "versions.json", canonical({"time": int(time.time()), "versions": report}))
    for key, (pin, published) in report.items():
        log(f"{key} — référence {pin}, publiée {published}")
    return report


def snapshot_check(before, after):
    for table, rows in before.items():
        require(
            table in after
            and all(after[table].get(pk) == fingerprint for pk, fingerprint in rows.items()),
            "Modification imprévue de la table " + table,
        )


def provision_host(c):
    execute("install", "-d", "-m", "0711", "-o", "root", "-g", "root", DATA)
    if c["proxbox"]:
        if not shutil.which("useradd"):
            raise Failure("useradd absent")
        if subprocess.run(["id", "-u", "proxbox-inventory"], capture_output=True).returncode:
            execute(
                "useradd",
                "--system",
                "--user-group",
                "--home-dir",
                DATA / "backend/state",
                "--shell",
                "/usr/sbin/nologin",
                "proxbox-inventory",
            )
        import pwd

        account = pwd.getpwnam("proxbox-inventory")
        require(
            account.pw_dir == str(DATA / "backend/state")
            and account.pw_shell == "/usr/sbin/nologin"
            and account.pw_uid != 0
            and account.pw_gid == grp.getgrnam("proxbox-inventory").gr_gid,
            "Compte système Proxbox homonyme divergent",
        )
        execute(
            "install", "-d", "-m", "0750", "-o", "root", "-g", "proxbox-inventory", DATA / "backend"
        )
        execute(
            "install",
            "-d",
            "-m",
            "0700",
            "-o",
            "proxbox-inventory",
            "-g",
            "proxbox-inventory",
            DATA / "backend/state",
        )
    if c["discovery_enabled"]:
        if subprocess.run(
            ["/usr/bin/python3", "-c", "import yaml"], capture_output=True
        ).returncode:
            execute("apt-get", "update")
            execute("apt-get", "install", "-y", "--no-install-recommends", "python3-yaml")
        docker_bridge(c)


def install(c, version=None, remove=False):
    from render import material, render

    current, old_plugins = check(c, remove, online=False)
    v = version or current
    require(v in MATRIX["netbox"], "Version hors matrice")
    installed = ETC / "installed.json"
    if remove:
        require(installed.exists(), "Extensions absentes")
        require(
            selected(c) == json.loads(secure(installed))["modules"],
            "Rétablir la sélection des modules installés avant retrait",
        )
    converged = False
    if installed.exists() and not remove and current == v:
        try:
            same_install(c)
            if c["proxbox"]:
                user(
                    "netbox",
                    APP / "api/bin/python",
                    "-EsB",
                    ROOT / "lib/backend.py",
                    "--verify-sdk",
                )
            converged = True
        except (Failure, FileNotFoundError):
            previous = json.loads(secure(installed))
            now = components.parts(sys.modules[__name__], c, v)
            changes = components.plan(sys.modules[__name__], c, previous, now)
            if changes is not None:
                return components.reconcile(sys.modules[__name__], c, previous, now, changes)
            log("Modification du cœur ou des modules, préparation d’une version isolée")
    if converged:
        log("Configuration et versions identiques. Vérification des services.")
        for unit in installed_services():
            if not active(unit):
                ctl("start", unit)
        local_health(c)
        if c["proxbox"]:
            s = json.loads(secure(ETC / "secrets.json"))
            # Ne jamais rejouer le provisionnement administrateur en réponse à
            # une simple panne de communication. Une revue inachevée est distincte.
            if not all(
                (ETC / f).is_file()
                for f in ("targets.approved.json", "fast.approved", "pve-token.sha256")
            ) or (
                json.loads(secure(ETC / "targets.review.json"))
                != json.loads(secure(ETC / "targets.approved.json"))
                or secure(ETC / "pve-token.sha256") != digest(secure(c["pve_secret_file"]))
                or (ETC / "pending-approval").exists()
            ):
                if not ep.provision(c, s):
                    log("Fichier d’approbation absent ou divergent. Consulter targets.review.json.")
                    return 3
            try:
                ep.health(c, s)
            except ep.MissingRegistration:
                log("Destination approuvée manquante, republication contrôlée")
                if not ep.provision(c, s):
                    return 3
                ep.health(c, s)
        return 0
    if installed.exists() and not remove:
        ensure_idle()
    if not remove and c["proxbox"]:
        require(address("localhost") == "127.0.0.1", "Boucle locale incohérente")
    if not remove:
        # Préparer les artefacts lourds hors interruption.
        if c["discovery_enabled"]:
            install_docker()
            for image in json.loads((ROOT / "locks/images.json").read_text()).values():
                if subprocess.run(
                    ["docker", "image", "inspect", image], capture_output=True, timeout=60
                ).returncode:
                    execute("docker", "pull", image)
        if c["proxbox"]:
            lock = ROOT / "locks/backend-py313.txt"
            reuse = (
                installed.exists()
                and (APP / "api").is_symlink()
                and json.loads(secure(installed)).get("parts", {}).get("venv") == digest_file(lock)
            )
            if reuse:
                api_dir = (APP / "api").resolve()
                try:
                    verify_pins(api_dir, lock)
                    user("netbox", api_dir / "bin/python", "-m", "pip", "check")
                    user(
                        "netbox",
                        api_dir / "bin/python",
                        "-EsB",
                        ROOT / "lib/backend.py",
                        "--verify-sdk",
                    )
                except (Failure, OSError):
                    reuse = False
            if reuse:
                log("Venv Proxbox vérifié et conservé")
            else:
                api_dir = APP / ("venv-" + os.urandom(5).hex())
                log("Préparation du venv indépendant Proxbox")
                env_build(api_dir, lock)
                user(
                    "netbox",
                    api_dir / "bin/python",
                    "-EsB",
                    ROOT / "lib/backend.py",
                    "--verify-sdk",
                )
    # À la mise à jour, les secrets et la configuration existent déjà. Tester le
    # candidat complet avant la moindre interruption de la version courante.
    candidate = None
    if version is not None or remove:
        candidate = prepare(c, v, old_plugins, remove)
        require(web(c), "Le site actif ne répond plus, bascule annulée")
    backup = cold_backup(c)
    atomic(TX, canonical({"state": "files", "backup": str(backup)}))
    before = ep.worker("snapshot")
    if not remove:
        log("Configuration des droits, des identités et des certificats")
        provision_host(c)
        s = material(c)
        if c["discovery_enabled"]:
            log("Vérification des modèles Diode et du profil Orb arrêté")
            diode_sources()
            render(c, s)
            execute(*COMPOSE, "--profile", "discovery", "config", "--quiet")
    if candidate is None:
        candidate = prepare(c, v, old_plugins, remove)
    if remove:
        atomic(TX, canonical({"state": "frozen", "backup": str(backup)}))
        if c["proxbox"]:
            ep.worker("disable")
        ctl("disable", "--now", PREFIX + "health.timer", *installed_services())
        if c["discovery_enabled"]:
            execute(*COMPOSE, "--profile", "discovery", "down")
        installed.unlink()
        atomic(ETC / "disabled", "1\n")
    else:
        if c["proxbox"]:
            write_link(APP / "api", api_dir)
        set_units(c)
        ctl("enable", *installed_services(), PREFIX + "health.timer")
    for f in MANAGED:
        src = (
            candidate / "netbox/netbox/configuration.py"
            if f == "configuration.py"
            else candidate / f
        )
        atomic(BASE / f, src.read_bytes(), 0o640, grp.getgrnam("netbox").gr_gid)
    write_link(candidate / "netbox/netbox/configuration.py", BASE / "configuration.py")
    if remove:
        timing.apply(sys.modules[__name__], c, True)
        set_units(c, True)
        for f in ("integrations-trust.pem", "integrations-diode.json"):
            (BASE / f).unlink(missing_ok=True)
    if not remove:
        atomic(TX, canonical({"state": "frozen", "backup": str(backup)}))
        manage(candidate, "migrate", "--no-input")
        if current != v:
            manage(candidate, "rebuild_config_context_cache")
    manage(candidate, "check")
    if not remove:
        manage(candidate, "migrate", "--check")
        if current != v:
            manage(candidate, "reindex", "--lazy")
    write_link(CURRENT, candidate)
    snapshot_check(before, ep.worker("snapshot"))
    log("Inventaire existant vérifié après migrations")
    resume(c)
    if remove:
        inspect_plugins(c, old_plugins - set(selected(c)))
        close_gate()
        log("Extensions retirées, données et sauvegarde conservées")
        return 0
    wait_for("services locaux", lambda: local_health(c) is None, 240)
    authorized = True
    if c["proxbox"]:
        log("Configuration de Proxbox et contrôle des empreintes")
        authorized = ep.provision(c, s)
    if authorized:
        health(c)
    else:
        public_https(c)
    snapshot_check(before, ep.worker("snapshot"))
    atomic(
        installed,
        canonical(
            {
                "signature": content_id(c, v),
                "parts": components.parts(sys.modules[__name__], c, v),
                "version": v,
                "backup": backup.name,
                "modules": selected(c),
                "files": generated_files(c),
                "code": str(ROOT),
            }
        ),
    )
    (ETC / "disabled").unlink(missing_ok=True)
    ctl("start", PREFIX + "health.timer")
    close_gate()
    if not authorized:
        log("Installation partielle. Revue des empreintes nécessaire.")
        return 3
    log("Installation vérifiée, aucune découverte lancée")
    return 0


def orb_running():
    if not (ETC / "active-discovery").exists():
        return False
    return (
        "orb"
        in execute(*COMPOSE, "--profile", "discovery", "ps", "--services", "--status", "running")
        .decode()
        .splitlines()
    )


def ensure_idle():
    require(not orb_running(), "Découverte active. Utiliser discovery-stop avant cette opération.")


def backup_now(c):
    ensure_idle()
    space(c)
    folder = cold_backup(c)
    # Aucune mutation métier n'a eu lieu. Une erreur de redémarrage ne justifie pas
    # d'écraser la base lorsqu'une simple reprise des services suffit.
    atomic(TX, canonical({"state": "freezing", "backup": str(folder)}))
    resume(c)
    close_gate()
    log("Sauvegarde vérifiée " + folder.name)
    return folder


def maintenance(c):
    running = orb_running()
    if running:
        discovery(c, "discovery-stop")
    folder = backup_now(c)
    atomic(folder / "automatic", "1")
    # Ne purger que les sauvegardes périodiques créées par notre propre timer.
    old = sorted(p for p in BACKUPS.iterdir() if not p.is_symlink() and (p / "automatic").is_file())
    for item in old[:-7]:
        if item.stat().st_mtime < time.time() - 30 * 86400:
            verify_backup(item)
            shutil.rmtree(item)
            log("Expiration de la sauvegarde automatique " + item.name)
    if c["timers"]["renew_days"]:
        renew = []
        for name in ("api", "gateway", "edge", "hydra"):
            d = ETC / "tls" / name
            if (d / "csr").is_file() and not (
                ETC / "certificates" / name / "fullchain.pem"
            ).exists():
                execute(
                    "openssl",
                    "verify",
                    "-no_check_time",
                    "-CAfile",
                    ETC / "tls/ca/cert",
                    d / "cert",
                )
                if subprocess.run(
                    [
                        "openssl",
                        "x509",
                        "-in",
                        d / "cert",
                        "-noout",
                        "-checkend",
                        str(c["timers"]["renew_days"] * 86400),
                    ],
                    capture_output=True,
                ).returncode:
                    renew.append(name)
        if renew:
            prev = json.loads(secure(ETC / "installed.json"))
            components.reconcile(sys.modules[__name__], c, prev, prev["parts"], {"tls"}, renew)
    wait_for("services après sauvegarde", lambda: local_health(c) is None, 240)
    health(c)
    if running and any(c["discovery"].get(k + "_minutes") for k in ("ip", "snmp", "ssh")):
        discovery(c, "discovery-start")


def discovery(c, action):
    require((ETC / "active-discovery").is_file(), "Diode non installé")
    if action == "discovery-stop":
        execute(*COMPOSE, "--profile", "discovery", "stop", "-t", "30", "orb")
        require(not orb_running(), "Orb encore actif")
        log("Orb arrêté")
        return
    s = json.loads(secure(ETC / "secrets.json"))
    if action == "discovery-report":
        result = diode_health(c, s, True)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        log(f"{len(result)} écarts lus dans Diode")
        return
    from render import policies

    require(policies(c)["orb"]["policies"], "Aucune politique active")
    require(not orb_running(), "Orb est déjà lancé")
    diode_health(c, s)
    # La vérification porte aussi sur le rendu effectif et les variables résolues.
    spec = json.loads(execute(*COMPOSE, "--profile", "discovery", "config", "--format", "json"))[
        "services"
    ]["orb"]
    require(
        spec["image"] == json.loads((ROOT / "locks/images.json").read_text())["orb"]
        and spec.get("restart") == "no",
        "Image ou politique de relance Orb inattendue",
    )
    try:
        execute(
            *COMPOSE, "--profile", "discovery", "up", "-d", "--no-deps", "--pull", "never", "orb"
        )
        time.sleep(4)
        require(orb_running(), "Orb a quitté prématurément. Examiner le journal du conteneur.")
    except BaseException:
        execute(*COMPOSE, "--profile", "discovery", "stop", "orb")
        raise
    log("Orb lancé à la demande. Vérifier les observations avec discovery-report.")


def show_status():
    for name in [
        *NB,
        "nginx",
        "postgresql",
        "redis-server",
        *installed_services(),
        "netbox-managed-update.timer",
        "netbox-managed-maintenance.timer",
        PREFIX + "health.timer",
        PREFIX + "sync.timer",
    ]:
        log(name + " " + ("actif" if active(name) else "inactif"))
    log("Transaction en attente" if TX.exists() else "Aucune transaction en attente")
    if (ETC / "active-discovery").exists():
        log("Orb " + ("actif" if orb_running() else "arrêté"))
    if (ETC / "active-proxbox").exists():
        log(
            "Fichier d’approbation "
            + ("présent" if (ETC / "targets.approved.json").exists() else "attendu")
        )
    if BACKUPS.exists():
        for path in sorted(BACKUPS.glob("2*/checksums.json"))[-5:]:
            log("Archive " + path.parent.name)


def diagnostic(c):
    show_status()
    failed = []

    def test(name, probe):
        try:
            probe()
            log(name + " OK")
        except Exception as e:
            failed.append(name)
            log(name + " — " + (str(e) if isinstance(e, Failure) else type(e).__name__))

    test("Déploiement", lambda: check(c))
    test("Nginx public", lambda: execute("nginx", "-t"))
    test("Fichiers statiques NetBox et Topology Views", lambda: check_static(CURRENT))
    test("TLS public et ACL", lambda: public_https(c))
    test("Worker RQ", lambda: require(ep.worker("rq")["ready"], "Worker absent ou trop ancien"))
    test("Relais", lambda: execute("nginx", "-t", "-c", STACK / "gateway.conf"))
    test("Django", lambda: manage(CURRENT, "check"))
    test("Migrations", lambda: manage(CURRENT, "migrate", "--check"))
    test("Dépendances", lambda: user("netbox", CURRENT / "venv/bin/python", "-m", "pip", "check"))
    if c["proxbox"]:
        test("Clé indépendante du backend", backend_key_check)
        test("TLS PVE", lambda: tls_test(c["pve_host"], 8006, c["trust_file"], pve=c))
        test("API et approbations", lambda: ep.health(c, json.loads(secure(ETC / "secrets.json"))))
    if c["discovery_enabled"]:
        test("Compose", lambda: execute(*COMPOSE, "--profile", "discovery", "config", "--quiet"))
        test(
            "Diode et retour du conteneur",
            lambda: diode_health(c, json.loads(secure(ETC / "secrets.json"))),
        )
    require(not failed, "Contrôles en échec : " + ", ".join(failed))


def target_version(old, explicit=None):
    key = lambda v: tuple(map(int, v.split(".")))
    allowed = [v for v in MATRIX["netbox"] if key(v)[:2] == key(old)[:2] and key(v) >= key(old)]
    selected = explicit.removeprefix("v") if explicit else max(allowed, key=key)
    require(selected in allowed, "Mise à jour incompatible ou hors matrice")
    return selected


def same_install(c):
    m = json.loads(secure(ETC / "installed.json"))
    require(
        m["modules"] == selected(c)
        and m["version"] == read_version()
        and m["signature"] == content_id(c, m["version"]),
        "Écart avec la configuration installée. Exécuter configure.",
    )
    for f, h in m["files"].items():
        require(digest_file(f) == h, "Fichier géré divergent : " + f)


def generated_files(c):
    files = [dst for dst, _ in units()]
    files += [
        STACK / "gateway.conf",
        BASE / "integrations-trust.pem",
        *map(lambda k: BASE / k, MANAGED),
    ]
    if c["discovery_enabled"]:
        files.extend(
            [
                BASE / "integrations-diode.json",
                *[
                    STACK / n
                    for n in (
                        "compose.json",
                        "agent.yaml",
                        ".env",
                        "ingress.conf",
                        "ca.pem",
                        "redis.conf",
                    )
                ],
            ]
        )
    return {str(p): digest_file(p) for p in files}


def metrics():
    info = {
        "utc": int(time.time()),
        "transaction": TX.exists(),
        "free_bytes": shutil.disk_usage("/var/lib").free,
        "services": {
            unit: active(unit)
            for unit in [*NB, *installed_services(), PREFIX + "sync.timer", PREFIX + "health.timer"]
        },
        "certificates": {},
    }
    for path in [Path("/etc/netbox-tls/fullchain.pem"), *(ETC / "tls").glob("*/cert")]:
        if path.is_file():
            expiry = (
                execute("openssl", "x509", "-noout", "-enddate", "-in", path)
                .decode()
                .strip()
                .split("=", 1)[1]
            )
            info["certificates"][path.parent.name] = int(ssl.cert_time_to_seconds(expiry))
    for k in ("versions", "sync-status", "inventory-status", "last-action"):
        if (DATA / (k + ".json")).is_file():
            info[k] = json.loads(secure(DATA / (k + ".json")))
    info["last_backup"] = max(
        (int(f.stat().st_mtime) for f in BACKUPS.glob("2*/checksums.json")), default=None
    )
    return info


def recent_backup():
    for path in sorted(BACKUPS.glob("2*/checksums.json"), reverse=True):
        if 0 <= time.time() - path.stat().st_mtime < 36 * 3600:
            # Le premier passage et chaque changement de fichier recalculent
            # les SHA-256. Ne pas relire plusieurs Gio toutes les cinq minutes.
            folder = path.parent
            require(not folder.is_symlink(), "Archive symbolique refusée")

            def signature():
                items = []
                for name in ("checksums.json", "netbox.dump", "files.tgz", "state.json"):
                    st = (folder / name).lstat()
                    require(
                        stat.S_ISREG(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022,
                        "Fichier de sauvegarde non protégé",
                    )
                    items.append([st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns])
                return digest([folder.name, items])

            stamp = DATA / "backup-verified.json"
            meta = signature()
            cached = json.loads(secure(stamp)) if stamp.is_file() else {}
            if cached.get("meta") == meta and 0 <= time.time() - cached["time"] < 86400:
                return True
            if not verify_backup(folder)["enabled"]:
                continue
            require(meta == signature(), "Archive modifiée pendant le contrôle")
            atomic(stamp, canonical({"time": int(time.time()), "meta": meta}))
            return True
    return False


def dispatch(a):
    import workflow

    op = a.command
    if op == "inventory" and a.action in ("status", "conflicts", "pause", "resume", "revoke"):
        workflow.early(sys.modules[__name__], a)
        return
    if op not in ("recover", "rollback", "status", "metrics", "discovery-stop", "sync-revoke"):
        release_info.restore_locks(MATRIX["netbox"])
    if op == "init":
        require(not TX.exists(), "Reprise nécessaire avec recover")
        init()
        return
    if op == "metrics":
        print(canonical(metrics()))
        return
    if op == "status":
        show_status()
        if (DATA / "sync-status.json").exists():
            log("Synchronisation " + secure(DATA / "sync-status.json"))
        return
    if op == "discovery-stop":
        discovery(None, op)
        return
    if TX.exists():
        require(op in ("install", "configure", "recover"), "Reprise requise avec recover")
        log("Reprise de la transaction précédente")
        recover()
    if op == "recover":
        return
    if op == "rollback":
        require(Path(a.archive).name == a.archive, "Identifiant seul attendu")
        folder = BACKUPS / a.archive
        verify_backup(folder)
        require(not GATE.exists(), "Déploiement natif en cours")
        ensure_idle()
        previous = cold_backup(None)
        log("État avant restauration " + previous.name)
        restore(folder)
        return
    if op == "versions":
        print(json.dumps(release_info.pins(sys.modules[__name__]), indent=2))
        return
    if op == "sync-revoke":
        (ETC / "sync.approved").unlink(missing_ok=True)
        ctl("disable", "--now", PREFIX + "sync.timer")
        return
    if op == "inventory" and workflow.early(sys.modules[__name__], a):
        return
    c = load_config()
    if op == "diagnose":
        diagnostic(c)
        return
    if op in ("check", "dry-run"):
        version, _ = check(c)
        log("Modules demandés " + ", ".join(selected(c)))
        if op == "dry-run":
            log("Plan sans écriture métier pour NetBox " + version)
            changes = None
            if (ETC / "installed.json").is_file():
                m = sys.modules[__name__]
                old = json.loads(secure(ETC / "installed.json"))
                changes = components.plan(m, c, old, components.parts(m, c, version))
            if changes is None:
                log(
                    "Sauvegarde à froid, environnement Python isolé, contrôles et migrations, statiques, validation, bascule"
                )
            elif changes:
                log(
                    "Mise à jour ciblée prévue sans substitution PostgreSQL : "
                    + ", ".join(sorted(changes))
                )
            else:
                log(
                    "Aucune reconstruction prévue, contrôle des services, du gestionnaire et des minuteurs"
                )
            if c["proxbox"]:
                log(
                    "Proxbox HTTPS, jeton v2 en lecture, approbation par empreintes. Aucune synchronisation."
                )
            if c["discovery_enabled"]:
                log("Diode, relais HTTPS, aucun démarrage Orb, réseau " + c["bridge_subnet"])
            for item in selected(c):
                log("Version demandée " + "==".join(MATRIX["plugins"][item]))
        return
    if op == "check-update":
        check_updates(c)
        log("Cible maximale admissible " + target_version(read_version()))
        return
    if op in ("install", "configure"):
        rc = install(c)
        timing.apply(sys.modules[__name__], c)
        log("Site " + c["netbox_host"] + " — " + ", ".join(selected(c)))
        if c["proxbox"]:
            log(
                "Proxmox "
                + c["pve_host"]
                + " — "
                + "mode "
                + c["sync"]["mode"]
                + ", "
                + str(len(c["guests"]))
                + " associations. Aucune synchronisation lancée."
            )
        if c["discovery_enabled"]:
            log(
                "Orb "
                + ("déjà en service" if orb_running() else "arrêté")
                + " — aucune politique lancée par cette commande."
            )
        return rc
    require((ETC / "installed.json").exists(), "Extensions absentes")
    if op == "uninstall":
        return install(c, remove=True)
    if op == "backup":
        backup_now(c)
        return
    if op == "maintenance":
        same_install(c)
        maintenance(c)
        same_install(c)
        return
    if op == "health":
        health(c)
        same_install(c)
        return
    same_install(c)
    if op in ("update", "upgrade"):
        if op == "update":
            check_updates(c, save=True)
            if (BASE / "pause-auto-update").exists():
                log("Mises à jour automatiques suspendues")
                return
        target = target_version(read_version(), getattr(a, "version", None))
        health(c)
        if target == read_version():
            log("Aucune autre version admise par la matrice")
            return
        return install(c, target)
    if op.startswith("discovery-"):
        discovery(c, op)
        return
    if op == "inventory" or (op == "sync-auto" and workflow.advanced()):
        return workflow.run(sys.modules[__name__], c, a, op == "sync-auto")
    if op in ("sync", "sync-authorize"):
        require(not workflow.advanced(), "Politique 2.1 active, utiliser inventory ou révoquer")
    if op == "sync-authorize":
        require(recent_backup(), "Aucune sauvegarde vérifiée récente, lancer backup")
        timing.authorize(sys.modules[__name__], c, a.policy)
        return
    require(op in ("sync", "sync-preview", "sync-auto") and c["proxbox"], "Proxbox requis")
    approved = getattr(a, "digest", None)
    s = json.loads(secure(ETC / "secrets.json"))
    if approved:
        require(re.fullmatch("[a-f0-9]{64}", approved), "Empreinte SHA-256 requise")
        saved = json.loads(secure(DATA / "preview.json"))
        require(
            saved["digest"] == approved and 0 <= time.time() - saved["time"] <= 900,
            "Empreinte absente ou périmée",
        )
    if approved or op == "sync-auto":
        require(not GATE.exists(), "Déploiement en cours")
        space(c)
        require(not (ETC / "pause-sync").exists(), "Synchronisation suspendue")
        require(recent_backup(), "Aucune sauvegarde vérifiée récente, lancer backup")
    result = ep.inventory_action(c, s, approved, op == "sync-auto")
    if approved or op == "sync-auto":
        log("Statistiques " + canonical(timing.record(result)))
    if op != "sync-auto":
        print(json.dumps(result, indent=2, ensure_ascii=False))
    log(
        f"{len(result['changes'])} décisions, {len(result['conflicts'])} conflits, SHA-256 {result['digest']}"
    )
    if approved:
        (DATA / "preview.json").unlink(missing_ok=True)
    if result["conflicts"] or result["missing"]:
        return 4


def cli():
    p = argparse.ArgumentParser(
        prog="netbox-deploy extensions",
        description="Extensions optionnelles du déploiement Debian NetBox",
    )
    sub = p.add_subparsers(dest="command", required=True)
    for name in (
        "init",
        "check",
        "dry-run",
        "install",
        "configure",
        "status",
        "diagnose",
        "health",
        "backup",
        "maintenance",
        "check-update",
        "update",
        "recover",
        "discovery-start",
        "discovery-stop",
        "discovery-report",
        "sync-preview",
        "sync-auto",
        "metrics",
        "versions",
        "sync-revoke",
    ):
        sub.add_parser(name)
    sub.add_parser("upgrade").add_argument("version")
    sub.add_parser("sync").add_argument("digest")
    sub.add_parser("sync-authorize").add_argument("policy")
    rb = sub.add_parser("rollback")
    rb.add_argument("archive")
    for sp in (rb, sub.add_parser("uninstall")):
        sp.add_argument("--confirm", action="store_true", required=True)
    import workflow

    workflow.args(sub)
    a = p.parse_args()
    require(os.geteuid() == 0, "Droits root requis")
    syslog.openlog("netbox-integrations")

    def interrupt(*args):
        raise Failure("Interruption reçue")

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, interrupt)
    log("Début " + a.command + (" " + a.action if a.command == "inventory" else ""))
    owned = not TX.exists()
    try:
        rc = dispatch(a) or 0
        if DATA.is_dir() and a.command in ("health", "sync", "sync-auto", "update", "maintenance"):
            atomic(
                DATA / "last-action.json",
                canonical({"action": a.command, "time": int(time.time()), "code": rc}),
            )
        log("Fin " + a.command + " code " + str(rc))
        return rc
    except Exception as exc:
        msg = str(exc) if isinstance(exc, Failure) else type(exc).__name__
        if isinstance(exc, FileNotFoundError):
            msg += " " + str(exc.filename)
        if isinstance(exc, KeyError):
            msg += " champ manquant dans la configuration ou le contrat API"
        log("Échec " + a.command + " — " + msg)
        if DATA.is_dir() and a.command in ("health", "sync", "sync-auto", "update", "maintenance"):
            try:
                atomic(
                    DATA / "last-action.json",
                    canonical({"action": a.command, "time": int(time.time()), "code": 1}),
                )
            except (Failure, OSError):
                pass
        if (
            TX.exists()
            and (owned or a.command in ("install", "configure"))
            and a.command != "rollback"
        ):
            try:
                recover()
                log("Reprise automatique terminée")
            except Exception as err:
                log("Reprise incomplète. Utiliser recover. " + type(err).__name__)
        return 1


if __name__ == "__main__":
    sys.exit(cli())
