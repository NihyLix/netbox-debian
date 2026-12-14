"""Construit les fichiers de service à partir des modèles amont épinglés."""

import base64
import grp
import ipaddress
import json
import os
import secrets
import subprocess
import tempfile
from pathlib import Path

import scope as limits
from common import BASE, DATA, ETC, ROOT, atomic, canonical, host, require, secure

STACK = DATA / "stack"
TLS = ETC / "tls"
EDGE = 18443
API = 18800


def policies(c):
    p = c["discovery"]
    require(
        not set(p)
        - {
            "allowed",
            "exclude",
            "ip",
            "snmp",
            "ssh",
            "ip_minutes",
            "snmp_minutes",
            "ssh_minutes",
            "credentials_file",
            "known_hosts_file",
            "ssh_driver",
        },
        "Option discovery inconnue",
    )
    periodic = {bool(limits.schedule(p, k)) for k in ("ip", "snmp", "ssh") if p[k]}
    require(len(periodic) <= 1, "Ne pas mélanger politiques périodiques et ponctuelles")
    allowed = [ipaddress.IPv4Network(v) for v in p["allowed"]]
    result = {}
    backends = {}
    count = 0
    for mode in ("ip", "snmp", "ssh"):
        targets = limits.targets(p, mode)
        if not targets:
            continue
        for target in targets:
            net = ipaddress.IPv4Network(target)
            require(any(net.subnet_of(n) for n in allowed), "Cible hors périmètre de découverte")
            require(
                mode == "ip" or "/" not in target,
                "SNMP et SSH exigent des adresses hôtes explicites",
            )
            count += net.num_addresses
        require(count <= 4096, "Périmètre supérieur à 4096 adresses par politique")
        if mode == "ip":
            backend = "network_discovery"
            scope = {"targets": targets, "ping_scan": True, "icmp_echo": True}
        elif mode == "snmp":
            backend = "snmp_discovery"
            scope = {
                "targets": [{"host": v} for v in targets],
                "authentication": {
                    "protocol_version": "SNMPv3",
                    "security_level": "authPriv",
                    "username": "${SNMP_USER}",
                    "auth_protocol": "SHA256",
                    "auth_passphrase": "${SNMP_AUTH}",
                    "priv_protocol": "AES",
                    "priv_passphrase": "${SNMP_PRIV}",
                },
            }
        else:
            require(p["ssh_driver"] == "ios", "Pilote SSH qualifié par le modèle : ios")
            backend = "device_discovery"
            scope = [
                {
                    "driver": "ios",
                    "hostname": v,
                    "username": "${SSH_USER}",
                    "password": "${SSH_PASSWORD}",
                    "optional_args": {
                        "ssh_strict": True,
                        "alt_host_keys": True,
                        "alt_key_file": "/opt/orb/trust/known_hosts",
                    },
                }
                for v in targets
            ]
        backends[backend] = {}
        result[backend] = {"inventaire": {"scope": scope, "config": limits.schedule(p, mode)}}
    backends["common"] = {
        "diode": {
            "target": f"grpcs://diode-edge:{EDGE}/diode",
            "agent_name": "inventaire",
            "client_id": "inventory-orb",
            "client_secret": "${DIODE_CLIENT_SECRET}",
        }
    }
    return {
        "orb": {"config_manager": {"active": "local"}, "backends": backends, "policies": result}
    }


def material(c):
    STACK.mkdir(mode=0o700, exist_ok=True, parents=True)
    private = ETC / "secrets.json"
    if not private.exists():
        require(
            not (DATA / "stack" / "pgdata" / "PG_VERSION").exists(),
            "Secrets OAuth absents pour une base existante",
        )
        keys = [
            "redis",
            "pg",
            "diode_db",
            "hydra_db",
            "hydra_system",
            "orb",
            "diode_to_netbox",
            "netbox_to_diode",
            "backend_key",
            "service_token",
        ]
        obj = {k: secrets.token_hex(24) for k in keys}
        obj["fernet"] = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
        obj["service_token"] = secrets.token_hex(20)
        atomic(private, canonical(obj))
    s = json.loads(secure(private))
    TLS.mkdir(mode=0o700, exist_ok=True)

    def openssl(*cmd):
        subprocess.run(
            ["openssl", *map(str, cmd)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )

    # Publication par renommage de répertoire pour ne jamais associer deux générations.
    ca = TLS / "ca"
    if not ca.exists():
        tmp = Path(tempfile.mkdtemp(dir=TLS))
        openssl(
            "req",
            "-x509",
            "-newkey",
            "rsa:3072",
            "-nodes",
            "-days",
            "1825",
            "-sha256",
            "-subj",
            "/CN=NetBox Integrations local CA",
            "-addext",
            "basicConstraints=critical,CA:TRUE,pathlen:0",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
            "-keyout",
            tmp / "key",
            "-out",
            tmp / "cert",
        )
        tmp.rename(ca)
    enabled = {"gateway"}
    if c["proxbox"]:
        enabled.add("api")
    if c["discovery_enabled"]:
        enabled.update({"edge", "hydra"})
    for name, san in {
        "api": "DNS:localhost,IP:127.0.0.1",
        "edge": "DNS:localhost,DNS:diode-edge,IP:127.0.0.1",
        "hydra": "DNS:hydra",
        "gateway": "DNS:localhost,IP:127.0.0.1,IP:"
        + str(ipaddress.IPv4Network(c["bridge_subnet"])[1]),
    }.items():
        if name not in enabled:
            continue
        dest = TLS / name
        override = ETC / "certificates" / name
        if override.exists() and any(override.iterdir()):
            cert = override / "fullchain.pem"
            key = override / "privkey.pem"
            secure(key)
            openssl(
                "verify",
                "-purpose",
                "sslserver",
                "-CAfile",
                c["trust_file"],
                "-untrusted",
                cert,
                cert,
            )
            for item in san.split(","):
                family, identity = item.split(":", 1)
                openssl(
                    "verify",
                    "-CAfile",
                    c["trust_file"],
                    "-untrusted",
                    cert,
                    "-verify_hostname" if family == "DNS" else "-verify_ip",
                    identity,
                    cert,
                )
            public = subprocess.check_output(["openssl", "x509", "-noout", "-pubkey", "-in", cert])
            private_key = subprocess.check_output(
                ["openssl", "pkey", "-pubout", "-in", key, "-passin", "pass:"],
                stderr=subprocess.DEVNULL,
            )
            require(public == private_key, f"Paire TLS incohérente pour {name}")
            dest.mkdir(mode=0o700, exist_ok=True)
            atomic(dest / "key", key.read_bytes())
            atomic(dest / "cert", cert.read_bytes())
            continue
        if not dest.exists():
            tmp = Path(tempfile.mkdtemp(dir=TLS))
            openssl(
                "req",
                "-new",
                "-newkey",
                "rsa:3072",
                "-nodes",
                "-subj",
                f"/CN={name}",
                "-keyout",
                tmp / "key",
                "-out",
                tmp / "csr",
            )
            atomic(
                tmp / "ext",
                f"subjectAltName={san}\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n",
            )
            openssl(
                "x509",
                "-req",
                "-in",
                tmp / "csr",
                "-CA",
                ca / "cert",
                "-CAkey",
                ca / "key",
                "-set_serial",
                str(secrets.randbits(126) + 1),
                "-days",
                "397",
                "-sha256",
                "-extfile",
                tmp / "ext",
                "-out",
                tmp / "cert",
            )
            tmp.rename(dest)
        openssl("verify", "-CAfile", ca / "cert", dest / "cert")
    bundle = Path(c["trust_file"]).read_bytes().rstrip() + b"\n" + (ca / "cert").read_bytes()
    atomic(BASE / "integrations-trust.pem", bundle, 0o644)
    for name in sorted(enabled):
        dest = (DATA / "backend") if name == "api" else STACK / name
        dest.mkdir(exist_ok=True, mode=0o755)
        group = (
            grp.getgrnam("proxbox-inventory").gr_gid
            if name == "api"
            else (65534 if name == "hydra" else 0)
        )
        atomic(dest / "tls.key", (TLS / name / "key").read_bytes(), 0o640, group)
        atomic(dest / "tls.crt", (TLS / name / "cert").read_bytes(), 0o644)
    atomic(STACK / "ca.pem", bundle, 0o644)
    if c["proxbox"]:
        atomic(DATA / "backend" / "ca.pem", bundle, 0o644)
        atomic(
            DATA / "backend" / "encryption.key",
            s["fernet"],
            0o640,
            grp.getgrnam("proxbox-inventory").gr_gid,
        )
    gateway(c)
    return s


def render(c, s):
    import yaml

    images = json.loads((ROOT / "locks/images.json").read_text())
    doc = yaml.safe_load((STACK / "sources/docker-compose.yaml").read_text())
    sv = doc["services"]
    doc["name"] = "netbox-inventory"
    n = ipaddress.IPv4Network(c["bridge_subnet"])
    relay_ip = str(n[3])
    for name, key in [
        ("ingress-nginx", "nginx"),
        ("diode-auth", "auth"),
        ("diode-auth-bootstrap", "auth"),
        ("diode-reconciler", "reconciler"),
        ("diode-ingester", "ingester"),
        ("postgres", "postgres"),
        ("redis", "redis"),
        ("hydra", "hydra"),
        ("hydra-migrate", "hydra"),
    ]:
        svc = sv[name]
        svc["image"] = images[key]
        svc["pull_policy"] = "missing"
        svc["networks"] = ["internal"]
        svc["security_opt"] = ["no-new-privileges:true"]
        svc["logging"] = {"driver": "json-file", "options": {"max-size": "10m", "max-file": "3"}}
    doc["networks"] = {
        "internal": {"internal": True},
        "uplink": {"external": True, "name": "netbox-inventory-uplink"},
    }
    doc.pop("volumes")
    sv["postgres"]["volumes"][0] = "./pgdata:/var/lib/postgresql/data"
    sv["redis"]["volumes"] = ["./redisdata:/data", "./redis.conf:/run/redis.conf:ro"]
    atomic(
        STACK / "redis.conf",
        "appendonly yes\ndir /data\nsave 60 1\nrequirepass " + s["redis"] + "\nport 6378\n",
        0o444,
    )
    sv["redis"]["command"] = ["redis-server", "/run/redis.conf"]
    sv["redis"].pop("environment", None)
    edge = sv["ingress-nginx"]
    edge["ports"] = [f"127.0.0.1:{EDGE}:{EDGE}"]
    edge["networks"] = {"internal": {}, "uplink": {"aliases": ["diode-edge"]}}
    edge["volumes"] = ["./ingress.conf:/etc/nginx/conf.d/default.conf:ro", "./edge:/tls:ro"]
    nginx = (
        (STACK / "sources/nginx.conf")
        .read_text()
        .replace(
            "listen 80;",
            f"listen {EDGE} ssl;\n  ssl_certificate /tls/tls.crt;\n  ssl_certificate_key /tls/tls.key;\n  ssl_protocols TLSv1.2 TLSv1.3;\n  access_log off;",
        )
        .replace("  listen [::]:80;", "")
    )
    atomic(STACK / "ingress.conf", nginx, 0o644)
    for service in (
        "redis",
        "postgres",
        "hydra",
        "diode-auth",
        "diode-ingester",
        "diode-reconciler",
        "ingress-nginx",
    ):
        sv[service]["restart"] = "on-failure"
    # Les travaux à exécution unique ne sont jamais considérés comme des services persistants.
    sv["hydra-migrate"]["depends_on"] = {"postgres": {"condition": "service_healthy"}}
    sv["hydra-migrate"]["restart"] = "on-failure:5"
    sv["hydra"]["depends_on"] = {"hydra-migrate": {"condition": "service_completed_successfully"}}
    sv["diode-auth"]["depends_on"] = {
        "diode-auth-bootstrap": {"condition": "service_completed_successfully"}
    }
    sv["diode-auth-bootstrap"].update(
        {
            "image": images["bootstrap"],
            "entrypoint": ["/bin/sh", "/clients/bootstrap-clients.sh"],
            "command": [],
            "restart": "no",
            "volumes": ["./oauth2:/clients:ro", "./ca.pem:/trust.pem:ro"],
            "environment": [],
        }
    )
    # L'adresse /32 est la seule admise sur le relais dédié au calcul des différences.
    sv["diode-reconciler"]["networks"] = {"internal": {}, "uplink": {"ipv4_address": relay_ip}}
    hydro = sv["hydra"]
    hydro["command"] = "serve all"
    hydro["user"] = "65534:65534"
    hydro["volumes"] = ["./hydra:/tls:ro"]
    hydro["environment"] += [
        "SERVE_TLS_ENABLED=true",
        "SERVE_TLS_CERT_PATH=/tls/tls.crt",
        "SERVE_TLS_KEY_PATH=/tls/tls.key",
    ]
    for key in ("diode-auth", "diode-reconciler"):
        sv[key].setdefault("volumes", []).append("./ca.pem:/trust.pem:ro")
        sv[key]["environment"] += ["SSL_CERT_FILE=/trust.pem"]
    sv["diode-auth-bootstrap"]["volumes"] = ["./oauth2:/clients:ro", "./ca.pem:/trust.pem:ro"]
    sv["diode-reconciler"]["volumes"] = ["./ca.pem:/trust.pem:ro"]
    sv["diode-reconciler"]["environment"] += ["AUTO_APPLY_CHANGESETS=false"]
    env = dict(
        line.split("=", 1)
        for line in (STACK / "sources/sample.env").read_text().splitlines()
        if line and not line.startswith("#")
    )
    env.update(
        REDIS_PASSWORD=s["redis"],
        POSTGRES_PASSWORD=s["pg"],
        DIODE_POSTGRES_PASSWORD=s["diode_db"],
        HYDRA_POSTGRES_PASSWORD=s["hydra_db"],
        HYDRA_SECRETS_SYSTEM_0=s["hydra_system"],
        DIODE_TO_NETBOX_CLIENT_SECRET=s["diode_to_netbox"],
        NETBOX_DIODE_PLUGIN_API_BASE_URL=f"https://{n[1]}:19444/api/plugins/diode",
        OAUTH2_PUBLIC_SERVER_URL="https://hydra:4444",
        OAUTH2_ADMIN_SERVER_URL="https://hydra:4445",
        HYDRA_URLS_SELF_ISSUER=f"https://diode-edge:{EDGE}/diode/auth",
        LOGGING_LEVEL="INFO",
        TELEMETRY_ENVIRONMENT="production",
        DIODE_NGINX_PORT=str(EDGE),
    )
    atomic(STACK / ".env", "".join(f"{k}={v}\n" for k, v in sorted(env.items())))
    creds = [
        {"client_id": k, "client_secret": v, "grant_types": ["client_credentials"], "scope": scope}
        for k, v, scope in [
            ("inventory-orb", s["orb"], "diode:ingest"),
            ("diode-to-netbox", s["diode_to_netbox"], "netbox:read netbox:write"),
            ("netbox-to-diode", s["netbox_to_diode"], "diode:read diode:write"),
        ]
    ]
    oauth = STACK / "oauth2"
    oauth.mkdir(exist_ok=True)
    atomic(
        oauth / "bootstrap-clients.sh",
        (ROOT / "templates/bootstrap-clients.sh").read_bytes(),
        0o555,
    )
    for client in creds:
        atomic(
            oauth / (client["client_id"] + ".json"),
            canonical(
                {
                    **client,
                    "response_types": ["token"],
                    "token_endpoint_auth_method": "client_secret_post",
                }
            ),
            0o444,
        )
    # Répertoire hôte 0700. L'UID non-root du conteneur doit pouvoir lire les deux montages.
    os.chmod(oauth, 0o755)
    os.chmod(STACK / "hydra", 0o755)
    orb_config = policies(c)
    atomic(STACK / "agent.yaml", yaml.safe_dump(orb_config), 0o444)
    orb_env = {
        "DIODE_CLIENT_SECRET": s["orb"],
        "SSL_CERT_FILE": "/trust.pem",
        "REQUESTS_CA_BUNDLE": "/trust.pem",
        "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH": "/trust.pem",
    }
    volumes = ["./agent.yaml:/opt/orb/agent.yaml:ro", "./ca.pem:/trust.pem:ro"]
    d = c["discovery"]
    if d["ssh"] or d["snmp"]:
        extra = json.loads(secure(d["credentials_file"]))
        keys = (["snmp_user", "snmp_auth", "snmp_priv"] if d["snmp"] else []) + (
            ["ssh_user", "ssh_password"] if d["ssh"] else []
        )
        for k in keys:
            require(bool(extra[k]), f"Identifiant {k} manquant")
            orb_env[k.upper()] = extra[k]
    if d["ssh"]:
        known = Path(d["known_hosts_file"])
        require(
            known.stat().st_uid == 0 and not known.stat().st_mode & 0o022, "known_hosts non protégé"
        )
        for addr in d["ssh"]:
            subprocess.run(
                ["ssh-keygen", "-F", addr, "-f", str(known)], stdout=subprocess.DEVNULL, check=True
            )
        volumes.append(str(known) + ":/opt/orb/trust/known_hosts:ro")
    sv["orb"] = {
        "image": images["orb"],
        "profiles": ["discovery"],
        "restart": "no",
        "command": ["run", "-c", "/opt/orb/agent.yaml"],
        "volumes": volumes,
        "environment": orb_env,
        "networks": ["uplink"],
        "cap_drop": ["ALL"],
        "cap_add": ["NET_RAW"] if d["ip"] else [],
        "security_opt": ["no-new-privileges:true"],
        "logging": edge["logging"],
    }
    # Compose interpolerait les dollars figurant dans les secrets SNMP/SSH, y compris dans un JSON.
    sv["orb"]["environment"] = {k: v.replace("$", "$$") for k, v in orb_env.items()}
    atomic(STACK / "compose.json", json.dumps(doc, indent=2) + "\n")
    atomic(
        BASE / "integrations-diode.json",
        canonical(
            {
                "diode_target": f"grpcs://localhost:{EDGE}/diode",
                "diode_target_override": f"grpcs://localhost:{EDGE}/diode",
                "diode_username": "diode",
                "netbox_to_diode_client_secret": s["netbox_to_diode"],
            }
        ),
        0o640,
        grp.getgrnam("netbox").gr_gid,
    )


def gateway(c):
    network = ipaddress.IPv4Network(c["bridge_subnet"])
    dest = STACK / "gateway"
    host_name = host(c["netbox_host"])
    parts = [
        "worker_processes 1;",
        "pid /run/netbox-integrations-gateway/pid;",
        "error_log stderr warn;",
        "events { worker_connections 128; }",
        "http {",
        "access_log off; server_tokens off; client_max_body_size 25m;",
        "ssl_protocols TLSv1.2 TLSv1.3;",
        f"ssl_certificate {dest}/tls.crt;",
        f"ssl_certificate_key {dest}/tls.key;",
    ]

    def route(location):
        return f"""location {location} {{
            proxy_set_header Host {host_name};
            proxy_set_header X-Forwarded-Proto https;
            proxy_set_header X-Forwarded-For $remote_addr;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-Host "";
            proxy_set_header Forwarded "";
            proxy_set_header Authorization $http_authorization;
            proxy_pass http://127.0.0.1:8001;
        }}"""

    if c["proxbox"]:
        parts.extend(
            [
                "server { listen 127.0.0.1:19443 ssl; server_name localhost; allow 127.0.0.1; deny all;",
                'if ($host != "localhost") { return 444; }',
                route("/api/"),
                "location / { return 403; } }",
            ]
        )
    if c["discovery_enabled"]:
        parts.extend(
            [
                f"server {{ listen {network[1]}:19444 ssl; server_name {network[1]}; allow {network[3]}/32; deny all;",
                f'if ($host != "{network[1]}") {{ return 444; }}',
            ]
        )
        for suffix in ("default-branch", "generate-diff", "bulk-plan"):
            parts.append(route("= /api/plugins/diode/" + suffix + "/"))
        parts.append("location / { return 403; } }")
    parts += ["}"]
    # Le maître nginx peut lire ces deux fichiers avant d'abandonner ses privilèges.
    atomic(STACK / "gateway.conf", "user www-data;\n" + "\n".join(parts) + "\n")
