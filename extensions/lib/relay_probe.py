"""Exécuté dans le namespace réseau Docker du réconciliateur."""

import json
import sys

from common import BASE, request, require

if __name__ == "__main__":
    d = json.load(sys.stdin)
    result = request(
        "https://" + d["gateway"] + ":19444/api/plugins/diode/default-branch/",
        headers={"Authorization": "Bearer " + d["token"]},
        ca=BASE / "integrations-trust.pem",
    )
    require("branch" in result, "Réponse Diode inattendue")
