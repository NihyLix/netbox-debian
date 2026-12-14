"""Point d'entrée du venv API. Aucun fichier du SDK installé n'est modifié."""

import functools
import hashlib
import importlib.metadata
import json
import ssl
import sys
from pathlib import Path
from urllib.parse import urlsplit

from common import DATA, require
from pve_tls import legacy_context

SDK_SHA = "b1e542f7cf0ecab46f3d67931fa0bbe01a0061141ac8bcb130dbb6e659613f01"
RULE = DATA / "backend/legacy.json"


def verify():
    from proxmox_sdk.sdk.backends import https

    require(
        importlib.metadata.version("proxmox-sdk") == "0.0.16.post3"
        and hashlib.sha256(Path(https.__file__).read_bytes()).hexdigest() == SDK_SHA,
        "Contrat du SDK modifié, vérifier le support TLS natif avant toute adaptation",
    )
    return https.HttpsBackend


def adapt(cls, rule_path=RULE):
    constructor = cls.__init__
    if getattr(constructor, "_inventory", False):
        return

    @functools.wraps(constructor)
    def create(self, **kw):
        constructor(self, **kw)
        dest = urlsplit(self._base_url)
        require(
            isinstance(self._ssl, ssl.SSLContext)
            and self._ssl.check_hostname
            and self._ssl.verify_mode == ssl.CERT_REQUIRED,
            "Validation TLS du SDK requise",
        )
        if rule_path.exists():
            rule = json.loads(rule_path.read_text())
            if (
                rule
                and dest.scheme == "https"
                and dest.hostname == rule["host"]
                and dest.port == 8006
            ):
                require("ipv4" in rule, "Autorisation PVE manquante")
                self._ssl = legacy_context(rule, dest.hostname, dest.port)

    create._inventory = True
    cls.__init__ = create


if __name__ == "__main__":
    cls = verify()
    if sys.argv[1:] != ["--verify-sdk"]:
        import uvicorn

        adapt(cls)
        uvicorn.main()
