#!/bin/sh
# Hydra reste sur le réseau interne. Aucun corps de réponse dans les journaux.
set -eu
server=https://hydra:4445/admin/clients
call() {
    curl --noproxy '*' --cacert /trust.pem --proto '=https' -sS --connect-timeout 3 --max-time 10 -o /dev/null -w '%{http_code}' "$@"
}
for port in 4444 4445; do
    tries=0
    while :; do
        rc=0
        code=$(call "https://hydra:$port/health/ready") || rc=$?
        case "$rc/$code" in
            0/200) break ;;
            6/*|7/*|28/*|52/*|56/*|0/429|0/502|0/503|0/504) ;;
            *) echo "Hydra $port indisponible, erreur permanente curl=$rc HTTP=$code" >&2; exit 1 ;;
        esac
        tries=$((tries+1))
        if [ "$tries" -ge 30 ]; then echo "Délai de disponibilité Hydra dépassé sur $port" >&2; exit 1; fi
        sleep 2
    done
done
for name in inventory-orb netbox-to-diode diode-to-netbox; do
    code=$(call "$server/$name")
    case "$code" in
        200) continue ;;
        404) created=$(call -H 'Content-Type: application/json' --data-binary "@/clients/$name.json" "$server")
             [ "$created" = 201 ] && [ "$(call "$server/$name")" = 200 ] || { echo "Création client OAuth refusée HTTP $created" >&2; exit 1; } ;;
        *) echo "Réponse Hydra inattendue (HTTP $code)" >&2; exit 1 ;;
    esac
done
