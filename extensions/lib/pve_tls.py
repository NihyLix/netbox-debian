"""Compatibilité limitée à une autorité dédiée et une destination définies par root."""

import hashlib
import re
import socket
import ssl
import stat
from pathlib import Path

from common import Failure, address, require


def transport_error(exc):
    e = exc.reason if isinstance(getattr(exc, "reason", None), BaseException) else exc
    if isinstance(e, ssl.SSLCertVerificationError):
        return f"Échec TLS X.509 code {e.verify_code} ({e.verify_message})"
    if isinstance(e, ssl.SSLError):
        return "Erreur de protocole TLS"
    if isinstance(e, socket.gaierror):
        return "Résolution DNS impossible"
    if isinstance(e, TimeoutError):
        return "Délai réseau dépassé"
    if isinstance(e, ConnectionRefusedError):
        return "Connexion refusée"
    if isinstance(e, OSError):
        return f"Transport réseau indisponible (errno {e.errno})"
    return "Réponse JSON invalide" if isinstance(e, ValueError) else "Échec de transport"


def policy(c):
    if c.get("pve_tls", "strict") == "strict":
        return None
    require(c["pve_tls"] == "legacy-ca", "Mode TLS PVE inconnu")
    path = Path(c["pve_ca_file"])
    s = path.lstat()
    require(
        path.is_absolute() and s.st_uid == 0 and stat.S_ISREG(s.st_mode) and not s.st_mode & 0o022,
        "Autorité PVE non protégée",
    )
    pem = path.read_text().strip()
    require(
        re.fullmatch(
            r"-----BEGIN CERTIFICATE-----\s+[a-zA-Z0-9/+=\s]+-----END CERTIFICATE-----", pem
        ),
        "Un seul certificat PEM de CA PVE attendu",
    )
    fp = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
    require(fp == c.get("pve_ca_sha256"), "Empreinte de CA PVE non approuvée")
    return {"host": c["pve_host"], "port": 8006, "pem": pem, "sha256": fp}


def negotiate(host, port, ctx):
    with socket.create_connection((host, port), 8) as raw:
        with ctx.wrap_socket(raw, server_hostname=host) as stream:
            return stream.getpeercert()


def legacy_context(rule, host, port):
    require(
        rule and host == rule["host"] and port == rule["port"] == 8006,
        "Exception TLS hors périmètre",
    )
    if "ipv4" in rule:
        require(address(host) == rule["ipv4"], "Résolution PVE hors approbation")
    # Une seule CA, aucun ajout au magasin système. La vérification stricte
    # est rejouée pour détecter la disparition du besoin après rotation.
    ctx = ssl.create_default_context(cadata=rule["pem"])
    require(ctx.cert_store_stats()["x509_ca"] == 1, "CA Proxmox invalide")
    ctx.verify_flags |= ssl.VERIFY_X509_STRICT
    try:
        negotiate(host, port, ctx)
    except ssl.SSLCertVerificationError as err:
        if err.verify_code != 92:
            raise
        ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    require(ctx.check_hostname and ctx.verify_mode == ssl.CERT_REQUIRED, "Contrôle TLS obligatoire")
    return ctx


def context(c, host, port):
    require(host == c["pve_host"] and port == 8006, "Hôte PVE divergent")
    rule = policy(c)
    if not rule:
        return ssl.create_default_context(cafile=c["trust_file"])
    try:
        return legacy_context(rule, host, port)
    except OSError as err:
        raise Failure(transport_error(err)) from None
