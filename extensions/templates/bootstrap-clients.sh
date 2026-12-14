#!/bin/sh
# Le serveur d'administration Hydra écoute uniquement sur le réseau interne.
set -eu
server=https://hydra:4445/admin/clients
for name in inventory-orb netbox-to-diode diode-to-netbox; do
    code=$(curl --cacert /trust.pem -sS --max-time 10 -o /dev/null -w '%{http_code}' "$server/$name")
    case "$code" in
        200) continue ;;
        404) curl --cacert /trust.pem -fsS --max-time 20 -o /dev/null -H 'Content-Type: application/json' --data-binary "@/clients/$name.json" "$server" ;;
        *) echo "Réponse Hydra inattendue (HTTP $code)" >&2; exit 1 ;;
    esac
done
