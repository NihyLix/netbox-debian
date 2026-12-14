#!/bin/bash
set -Eeuo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C
umask 027

conf=/etc/netbox-deploy
tls_dir=/etc/netbox-tls
app=/opt/netbox-managed
data=/var/lib/netbox-managed
backups=/var/backups/netbox-managed
upstream=https://github.com/netbox-community/netbox.git
version_re='^v[0-9]+\.[0-9]+\.[0-9]+$'

log() { printf '%s %s\n' "$(date -Is)" "$*"; }
die() { log "$*" >&2; exit 1; }
usage() {
    cat <<'HELP'
sudo bash netbox-debian.sh install HOTE_NETBOX SOURCE_ADMIN [SOURCE_ADMIN ...]
sudo netbox-deploy {backup|health|maintenance|check-update|update|admin}
sudo netbox-deploy upgrade vX.Y.Z
sudo bash netbox-debian.sh extensions init
sudo netbox-deploy extensions --help
HELP
}
task=${1:-help}
case "$task" in help|-h|--help) usage; exit 0;; esac
# Le module prend le même verrou que le déploiement natif. Aucun appel récursif.
if [[ $task = extensions ]] || { [[ $task =~ ^(check-update|update|upgrade)$ ]] &&
        [[ -e /etc/netbox-integrations/installed.json || -e /var/lib/netbox-integrations.transaction ]]; }; then
    [[ $task != extensions ]] || shift
    checkout=$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")
    module=/opt/netbox-integrations/current/bin/netbox-integrations
    if [[ -f $checkout/extensions/bin/netbox-integrations ]]; then
        module=$checkout/extensions/bin/netbox-integrations
    fi
    [[ -f $module ]] || die 'Exécuter depuis le dépôt complet avec le dossier extensions.'
    exec /bin/bash "$module" "$@"
fi
[[ $EUID = 0 ]] || die 'Exécuter en root.'
exec 9>/run/lock/netbox-deploy.lock
flock -w 120 9 || die 'Une opération NetBox est déjà en cours.'
if [[ -z ${INVOCATION_ID:-} ]]; then
    exec > >(tee >(logger -t netbox-deploy)) 2>&1
fi

work=
gate=
restart_old=0
new_release=
permit=/run/netbox-deploy-allow-start
cleanup() {
    local rc=$?
    if (( rc != 0 )); then
        log "Échec de $task (code $rc)."
        if [[ -n $gate ]]; then
            rm -f -- "$permit"
            systemctl stop netbox-managed-worker netbox-managed-web || true
            log "Accès fermé. Consulter $gate et la procédure de reprise."
        elif (( restart_old )); then
            systemctl start netbox-managed-web netbox-managed-worker || true
        fi
        if [[ -z $gate && -n $new_release ]]; then rm -rf -- "$new_release"; fi
    fi
    if [[ -n $work && -d $work ]]; then rm -rf -- "$work"; fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

write_file() {
    local path=$1 mode=$2 group=${3:-root} temporary
    temporary=$(mktemp "${path}.XXXXXX")
    cat > "$temporary"
    chown "root:$group" "$temporary"
    chmod "$mode" "$temporary"
    if cmp -s "$temporary" "$path" && [[ $(stat -c '%a:%G' "$path") = "${mode#0}:$group" ]]; then
        rm -- "$temporary"
    else
        mv -Tf -- "$temporary" "$path"
    fi
}

latest_release() {
    curl -fsS --retry 3 --connect-timeout 10 --max-time 40 \
        https://api.github.com/repos/netbox-community/netbox/releases/latest |
        jq -er 'select(.draft == false and .prerelease == false) | .tag_name'
}

as_user() { runuser -u netbox -- "$@"; }
as_pg() { runuser -u postgres -- "$@"; }
manage() {
    local release=$1
    shift
    as_user "$release/venv/bin/python" "$release/netbox/manage.py" "$@"
}
installed_release() { cat "$app/current/.deployed-version"; }

generate_tls() {
    local san=$1 previous_tls=${2:-}
    work=$(mktemp -d "${tls_dir}.XXXXXX")
    openssl req -x509 -newkey rsa:3072 -noenc -sha256 -days 365 \
        -subj '/CN=NetBox' -addext "subjectAltName=$san" \
        -addext 'basicConstraints=critical,CA:FALSE' \
        -addext 'keyUsage=critical,digitalSignature,keyEncipherment' \
        -addext 'extendedKeyUsage=serverAuth' \
        -keyout "$work/privkey.pem" -out "$work/fullchain.pem"
    chmod 0600 "$work/privkey.pem"
    chmod 0644 "$work/fullchain.pem"
    if [[ -n $previous_tls ]]; then
        mv -T -- "$tls_dir" "$previous_tls"
    fi
    if ! mv -T -- "$work" "$tls_dir"; then
        if [[ -n $previous_tls ]]; then mv -T -- "$previous_tls" "$tls_dir"; fi
        die 'Impossible de mettre en place le certificat autosigné.'
    fi
    work=
    log "Certificat autosigné créé pour $NETBOX_HOST."
}

tls_matches_host() {
    local cert=$1 identity_check=$2
    if [[ $identity_check = -verify_hostname ]]; then
        openssl x509 -in "$cert" -noout -ext subjectAltName | grep -F 'DNS:' >/dev/null ||
            return 1
    fi
    if openssl verify -auth_level 2 -purpose sslserver "$identity_check" "$NETBOX_HOST" \
        -untrusted "$cert" "$cert"; then
        return 0
    fi
    [[ $(grep -c '^-----BEGIN CERTIFICATE-----$' "$cert") = 1 ]] &&
        openssl verify -auth_level 2 -check_ss_sig -purpose sslserver "$identity_check" "$NETBOX_HOST" \
            -trusted "$cert" "$cert"
}

prepare_tls() {
    local cert="$tls_dir/fullchain.pem" key="$tls_dir/privkey.pem"
    local san="DNS:$NETBOX_HOST" identity_check=-verify_hostname
    local entry cert_public key_public previous_identity=-verify_hostname previous_tls
    if (( host_is_ip )); then
        san="IP:$NETBOX_HOST"
        identity_check=-verify_ip
    fi

    [[ ! -L $tls_dir ]] || die 'Le dossier TLS doit être un répertoire local.'
    install -d -o root -g root -m 0700 "$tls_dir"
    entry=$(find "$tls_dir" -mindepth 1 -maxdepth 1 -print -quit)
    if [[ -z $entry ]]; then generate_tls "$san"; fi

    [[ -f $cert && ! -L $cert && -s $cert && -f $key && ! -L $key && -s $key ]] ||
        die "Le dossier TLS doit contenir fullchain.pem et privkey.pem."
    [[ $(stat -c '%u:%a' "$key") = 0:600 ]] ||
        die 'La clé TLS doit appartenir à root avec les droits 0600.'
    cert_public=$(openssl x509 -in "$cert" -noout -pubkey) ||
        die 'Certificat PEM illisible.'
    key_public=$(openssl pkey -in "$key" -passin pass: -check -noout >/dev/null &&
        openssl pkey -in "$key" -passin pass: -pubout) ||
        die 'Clé privée PEM invalide ou protégée par un mot de passe.'
    [[ $cert_public = "$key_public" ]] || die 'La clé privée ne correspond pas au certificat.'

    if ! tls_matches_host "$cert" "$identity_check" >/dev/null 2>&1; then
        [[ $previous_host =~ ^[0-9]+(\.[0-9]+){3}$ ]] && previous_identity=-verify_ip
        [[ -n $previous_host && $previous_host != "$NETBOX_HOST" &&
            $(openssl x509 -in "$cert" -noout -subject -nameopt RFC2253) = 'subject=CN=NetBox' &&
            $(grep -c '^-----BEGIN CERTIFICATE-----$' "$cert") = 1 ]] &&
            openssl verify -no_check_time -check_ss_sig -purpose sslserver "$previous_identity" "$previous_host" \
                -trusted "$cert" "$cert" >/dev/null 2>&1 ||
            die "Certificat invalide pour $NETBOX_HOST. Fournir un certificat et une clé couvrant cette adresse."
        previous_tls=$(mktemp -d "${tls_dir}.previous.XXXXXX")
        generate_tls "$san" "$previous_tls"
        log "Ancien certificat et clé conservés dans $previous_tls."
    fi
    log "Certificat HTTPS validé pour $NETBOX_HOST."
}

write_site() {
    write_file "$conf/site.env" 0600 <<EOF
NETBOX_HOST=$NETBOX_HOST
ADMIN_CIDRS="${ADMIN_CIDRS[*]}"
EOF
}

prepare_host() {
    . /etc/os-release
    [[ $ID = debian && $VERSION_ID = 13 ]] || die 'Debian 13 requis.'
    command -v systemctl >/dev/null && [[ -d /run/systemd/system ]] || die 'systemd requis.'
    export DEBIAN_FRONTEND=noninteractive
    apt-get update
    apt-get -o DPkg::Lock::Timeout=120 install -y --no-install-recommends ca-certificates curl jq git openssl \
        nginx postgresql redis-server python3-venv python3-dev build-essential \
        libpq-dev libxml2-dev libxslt1-dev libffi-dev libssl-dev zlib1g-dev \
        unattended-upgrades systemd-timesyncd
    prepare_tls
    getent passwd netbox >/dev/null || useradd --system --user-group --home-dir "$data" \
        --shell /usr/sbin/nologin netbox
    install -d -m 0755 "$app" "$app/releases" "$data"
    install -d -o netbox -g netbox -m 0750 "$data/media" "$data/scripts" "$data/reports"
    install -d -m 0750 -o root -g netbox "$conf"
    install -d -m 0700 "$backups"
    systemctl enable --now postgresql redis-server systemd-timesyncd
    if [[ $(as_pg psql -XAt -d postgres -c "SELECT 1 FROM pg_roles WHERE rolname='netbox'") != 1 ]]; then
        as_pg createuser --no-superuser --no-createdb --no-createrole netbox
    fi
    if [[ $(as_pg psql -XAt -d postgres -c "SELECT 1 FROM pg_database WHERE datname='netbox'") != 1 ]]; then
        as_pg createdb -O netbox netbox
    fi
    as_pg psql -X -v ON_ERROR_STOP=1 -d netbox -c 'REVOKE CONNECT ON DATABASE netbox FROM PUBLIC;'
    as_user psql -XAt -v ON_ERROR_STOP=1 -d netbox -c 'SELECT 1' >/dev/null
    [[ $(redis-cli -h 127.0.0.1 ping) = PONG ]] || die 'Redis local indisponible.'

    if [[ ! -s $conf/secrets.py ]]; then
        {
            printf "SECRET_KEY = '%s'\n" "$(openssl rand -hex 48)"
            printf "API_TOKEN_PEPPERS = {1: '%s'}\n" "$(openssl rand -hex 48)"
        } | write_file "$conf/secrets.py" 0640 netbox
    fi
    if [[ ! -e $conf/configuration.py ]]; then
        write_file "$conf/configuration.py" 0640 netbox <<EOF
from pathlib import Path

exec(Path('$conf/secrets.py').read_text())
ALLOWED_HOSTS = ['$NETBOX_HOST']
CSRF_TRUSTED_ORIGINS = ['https://$NETBOX_HOST']
DATABASES = {'default': {'ENGINE': 'django.db.backends.postgresql',
                         'NAME': 'netbox', 'USER': 'netbox',
                         'HOST': '/var/run/postgresql'}}
REDIS = {
    'tasks': {'HOST': '127.0.0.1', 'PORT': 6379, 'DATABASE': 0, 'SSL': False},
    'caching': {'HOST': '127.0.0.1', 'PORT': 6379, 'DATABASE': 1, 'SSL': False},
}
DEBUG = False
LOGIN_REQUIRED = True
LOGIN_TIMEOUT = 28800
CSRF_COOKIE_SECURE = True
SESSION_COOKIE_SECURE = True
MEDIA_ROOT = '$data/media'
SCRIPTS_ROOT = '$data/scripts'
REPORTS_ROOT = '$data/reports'
TIME_ZONE = 'Europe/Paris'
EOF
    elif [[ -n $migrated_config ]]; then
        printf '%s\n' "$migrated_config" | write_file "$conf/configuration.py" 0640 netbox
    fi

    install -m 0755 "$(readlink -f "${BASH_SOURCE[0]}")" /usr/local/sbin/netbox-deploy.new
    mv -Tf /usr/local/sbin/netbox-deploy.new /usr/local/sbin/netbox-deploy
    install -d -m 0755 /etc/systemd/journald.conf.d /etc/systemd/system/apt-daily-upgrade.timer.d
    write_file /etc/systemd/journald.conf.d/60-netbox-deploy.conf 0644 <<'EOF'
[Journal]
Storage=persistent
SystemMaxUse=1G
EOF
    install -d -m 2755 -o root -g systemd-journal /var/log/journal
    systemctl restart systemd-journald
    journalctl --flush
    write_file /etc/apt/apt.conf.d/52netbox-deploy 0644 <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
#clear Unattended-Upgrade::Origins-Pattern;
Unattended-Upgrade::Origins-Pattern {
    "origin=Debian,codename=${distro_codename}-security,label=Debian-Security";
};
Unattended-Upgrade::Automatic-Reboot "false";
EOF
    write_file /etc/systemd/system/apt-daily-upgrade.timer.d/60-netbox-deploy.conf 0644 <<'EOF'
[Timer]
OnCalendar=
OnCalendar=*-*-* 05:30:00 Europe/Paris
RandomizedDelaySec=15min
EOF
}

configure_services() {
    local kind command cidr
    for kind in web worker; do
        if [[ $kind = web ]]; then
            command="$app/current/venv/bin/gunicorn --bind 127.0.0.1:8001 --workers 3 --threads 2 --timeout 120 --max-requests 5000 --max-requests-jitter 500 netbox.wsgi"
        else
            command="$app/current/venv/bin/python manage.py rqworker"
        fi
        write_file "/etc/systemd/system/netbox-managed-$kind.service" 0644 <<EOF
[Unit]
Description=NetBox ($kind)
After=postgresql.service redis-server.service
Requires=postgresql.service redis-server.service
ConditionPathExists=$app/current/.deployed-version


[Service]
User=netbox
Group=netbox
WorkingDirectory=$app/current/netbox
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=PYTHONUNBUFFERED=1
ExecCondition=/bin/sh -c 'test ! -e $data/upgrade.pending || test -e $permit'
ExecStart=$command
Restart=on-failure
UMask=0027
NoNewPrivileges=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectSystem=strict
ProtectHome=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
CapabilityBoundingSet=
ReadWritePaths=$data

[Install]
WantedBy=multi-user.target
EOF
    done

    {
        cat <<'EOF'
geo $realip_remote_addr $netbox_admin_allowed {
    default 0;
EOF
        for cidr in "${ADMIN_CIDRS[@]}"; do
            printf '    %s 1;\n' "$cidr"
        done
        cat <<EOF
}
log_format netbox_safe '\$realip_remote_addr [\$time_local] "\$request_method \$uri" \$status \$body_bytes_sent';
server {
    listen 443 ssl default_server;
    server_name $NETBOX_HOST;
    ssl_certificate $tls_dir/fullchain.pem;
    ssl_certificate_key $tls_dir/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    server_tokens off;
    client_max_body_size 25m;
    access_log /var/log/nginx/netbox-access.log netbox_safe;
    error_log /var/log/nginx/netbox-error.log warn;

    if (\$netbox_admin_allowed = 0) { return 403; }
    if (\$host != "$NETBOX_HOST") { return 444; }
    if (-f $data/upgrade.pending) { return 503; }

    location /static/ {
        alias $app/current/netbox/static/;
    }
    location / {
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For \$realip_remote_addr;
        proxy_set_header X-Real-IP \$realip_remote_addr;
        proxy_set_header X-Forwarded-Host "";
        proxy_set_header X-Forwarded-Port "";
        proxy_set_header X-Forwarded-SSL "";
        proxy_set_header X-Forwarded-Protocol "";
        proxy_set_header Forwarded "";
        proxy_set_header Authorization \$http_authorization;
        proxy_read_timeout 125s;
        proxy_pass http://127.0.0.1:8001;
    }
}
EOF
    } | write_file /etc/nginx/sites-available/netbox-managed 0644
    if [[ -L /etc/nginx/sites-enabled/default &&
        $(readlink -f /etc/nginx/sites-enabled/default) = /etc/nginx/sites-available/default ]]; then
        rm /etc/nginx/sites-enabled/default
    fi
    ln -sfn /etc/nginx/sites-available/netbox-managed /etc/nginx/sites-enabled/netbox-managed
    nginx -t
    systemctl enable --now nginx
    systemctl reload nginx

    local job schedule
    for job in maintenance update; do
        schedule='*-*-* 01:45:00 Europe/Paris'
        [[ $job != update ]] || schedule='Sun *-*-* 03:15:00 Europe/Paris'
        write_file "/etc/systemd/system/netbox-managed-$job.service" 0644 <<EOF
[Unit]
Description=NetBox ($job)
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/netbox-deploy $job
TimeoutStartSec=90min
EOF
        write_file "/etc/systemd/system/netbox-managed-$job.timer" 0644 <<EOF
[Unit]
Description=Planification NetBox ($job)

[Timer]
OnCalendar=$schedule
Persistent=$([[ $job = maintenance ]] && echo true || echo false)

[Install]
WantedBy=timers.target
EOF
    done
    systemctl daemon-reload
    systemctl enable netbox-managed-web netbox-managed-worker
    systemctl enable --now apt-daily.timer apt-daily-upgrade.timer netbox-managed-maintenance.timer netbox-managed-update.timer
    systemctl restart apt-daily-upgrade.timer netbox-managed-maintenance.timer netbox-managed-update.timer
}

check_health() {
    local endpoint status
    systemctl is-active --quiet netbox-managed-web || return 1
    systemctl is-active --quiet netbox-managed-worker || return 1
    [[ $(as_user psql -XAt -d netbox -c 'SELECT 1') = 1 ]] || return 1
    [[ $(redis-cli -h 127.0.0.1 ping) = PONG ]] || return 1
    endpoint=http://127.0.0.1:8001/login/
    status=$(curl -fsS --max-time 8 -o /dev/null -w '%{http_code}' \
        -H "Host: $NETBOX_HOST" -H 'X-Forwarded-Proto: https' "$endpoint") || return 1
    [[ $status = 200 ]]
}

backup() {
    local stamp destination
    stamp=$(date -u +%Y%m%dT%H%M%SZ)
    work=$(mktemp -d "$backups/.pending.XXXXXX")
    destination="$backups/$stamp-${work##*.}"
    as_pg pg_dump --format=custom --lock-wait-timeout=30s netbox > "$work/netbox.dump"
    pg_restore --list "$work/netbox.dump" >/dev/null
    tar -C / -czf "$work/files.tar.gz" "${conf#/}" "${data#/}/media" \
        "${data#/}/scripts" "${data#/}/reports"
    tar -tzf "$work/files.tar.gz" >/dev/null
    installed_release > "$work/version"
    (cd "$work" && sha256sum netbox.dump files.tar.gz version > SHA256SUMS)
    mv -T -- "$work" "$destination"
    work=
    LAST_BACKUP=$destination
    log "Sauvegarde vérifiée : $destination"
}

prepare_release() {
    local candidate=$1 requirements="$conf/local_requirements.txt"
    if [[ ! -e $requirements ]]; then
        requirements="$app/current/local_requirements.txt"
    fi
    if [[ -f $requirements ]]; then
        install -m 0640 -o root -g netbox "$requirements" "$candidate/local_requirements.txt"
        log "Dépendances locales chargées depuis $requirements."
    fi

    # Les extras sont autorisés dans requirements.txt, mais pas dans un fichier de contraintes pip.
    sed -E 's/^([[:alnum:]_.-]+)\[[^]]+\]/\1/' "$candidate/requirements.txt" \
        > "$candidate/core-constraints.txt"
    chown -hR netbox:netbox "$candidate"
    log 'Préparation de la version cible et contrôle des extensions avant la bascule.'
    (
        umask 022
        local -a pip_env=(HOME="$data" PIP_NO_CACHE_DIR=1 PIP_CONSTRAINT="$candidate/core-constraints.txt")
        if grep -Fq -- '--readonly' "$candidate/upgrade.sh"; then
            as_user env "${pip_env[@]}" PYTHON=/usr/bin/python3 bash "$candidate/upgrade.sh" --readonly
        else
            # Les premières versions 4.x n’ont pas de mode sans migration.
            as_user /usr/bin/python3 -m venv "$candidate/venv" || exit 1
            local -a requirements_args=(-r "$candidate/requirements.txt")
            if [[ -s $candidate/local_requirements.txt ]]; then
                requirements_args+=(-r "$candidate/local_requirements.txt")
            fi
            as_user env "${pip_env[@]}" "$candidate/venv/bin/python" -m pip install wheel "${requirements_args[@]}"
        fi
    ) || die 'Échec de préparation. Vérifier les dépendances locales et leur compatibilité.'
    test -x "$candidate/venv/bin/gunicorn" || die 'Serveur applicatif absent de la version cible.'
    as_user "$candidate/venv/bin/python" -m pip check ||
        die 'Dépendances Python incompatibles dans la version cible.'
    manage "$candidate" check ||
        die 'La version cible ne charge pas la configuration ou les extensions actives. Vérifier local_requirements.txt et la compatibilité des plugins.'
}

migrate_release() {
    local candidate=$1
    manage "$candidate" migrate --no-input
    manage "$candidate" trace_paths --no-input
    if grep -Fq rebuild_config_context_cache "$candidate/upgrade.sh"; then
        manage "$candidate" rebuild_config_context_cache
    fi
    if grep -Eq '^zensical==' "$candidate/core-constraints.txt"; then
        (cd "$candidate" && as_user "$candidate/venv/bin/zensical" build)
    else
        (cd "$candidate" && as_user "$candidate/venv/bin/mkdocs" build)
    fi
    manage "$candidate" collectstatic --no-input
    manage "$candidate" remove_stale_contenttypes --no-input
    manage "$candidate" reindex --lazy
    manage "$candidate" clearsessions
}

deploy() {
    local target=$1 old=${2:-} candidate="$app/releases/$1"
    local tree old_umask
    [[ $target =~ $version_re ]] || die 'Version stable invalide.'
    [[ ! -e $candidate ]] || die "Répertoire existant : $candidate. Consulter le README."
    work=$(mktemp -d)
    tree=$work/upstream
    git init -q "$tree"
    git -C "$tree" fetch --no-tags --depth=1 "$upstream" "refs/tags/$target"
    git -C "$tree" rev-parse 'FETCH_HEAD^{commit}' > "$work/commit"
    log "NetBox $target, commit $(cat "$work/commit")."
    install -d -m 0755 "$candidate"
    new_release=$candidate
    old_umask=$(umask)
    umask 022
    git -C "$tree" archive 'FETCH_HEAD^{commit}' | tar -xf - -C "$candidate"
    umask "$old_umask"
    rm -rf -- "$work"
    work=
    ln -s "$conf/configuration.py" "$candidate/netbox/netbox/configuration.py"

    prepare_release "$candidate"

    if [[ -n $old ]]; then
        restart_old=1
        systemctl stop netbox-managed-web netbox-managed-worker
        backup
    fi
    gate="$data/upgrade.pending"
    printf 'Ancienne version : %s\nCible : %s\nSauvegarde : %s\n' \
        "${old:-aucune}" "$target" "${LAST_BACKUP:-aucune}" > "$gate"
    chmod 0644 "$gate"
    restart_old=0

    printf '%s\n' "$target" > "$candidate/.deployed-version"
    migrate_release "$candidate"
    manage "$candidate" check
    chown -hR root:root "$candidate"
    ln -sfn "$candidate" "$app/.next"
    mv -Tf "$app/.next" "$app/current"
    touch "$permit"
    systemctl restart netbox-managed-web netbox-managed-worker

    wait_health || die 'La vérification après mise à jour a échoué.'
    rm -- "$permit" "$gate"
    gate=
    log "NetBox $target opérationnel."
}

wait_health() {
    local attempt
    for ((attempt=1; attempt<=25; attempt++)); do
        if check_health 2>/dev/null; then return 0; fi
        sleep 3
    done
    return 1
}

check_space() {
    local path used
    for path in "$backups" "$app" "$data" /var/lib/postgresql; do
        used=$(df -P "$path" | awk 'NR==2 {sub(/%/,"",$5); print $5}')
        [[ $used =~ ^[0-9]+$ && $used -lt 85 ]] || die "Disque utilisé à 85 % ou plus : $path."
    done
}

validate_admin_cidr() {
    local cidr=$1 octet='(0|[1-9][0-9]{0,2})' prefix value address=0
    local -a octets
    [[ $cidr =~ ^$octet(\.$octet){3}/([1-9]|[12][0-9]|3[012])$ ]] ||
        die "CIDR admin IPv4 invalide : $cidr (préfixe de /1 à /32)."
    prefix=${cidr##*/}
    IFS=. read -r -a octets <<< "${cidr%/*}"
    for value in "${octets[@]}"; do
        (( 10#$value <= 255 )) || die "Octet IPv4 hors plage : $cidr."
        address=$(( (address << 8) | 10#$value ))
    done
    (( (address & ((1 << (32 - prefix)) - 1)) == 0 )) ||
        die "Indiquer l’adresse de réseau pour le CIDR admin : $cidr."
}

if [[ $task = install ]]; then
    [[ $# -ge 3 ]] || die 'Usage : install HOTE_NETBOX SOURCE_ADMIN [SOURCE_ADMIN ...]'
    NETBOX_HOST=$2
    ADMIN_CIDRS=("${@:3}")
    label='[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?'
    host_is_ip=0
    if [[ $NETBOX_HOST =~ ^[0-9]+(\.[0-9]+){3}$ ]]; then
        validate_admin_cidr "$NETBOX_HOST/32"
        host_is_ip=1
    else
        [[ ${#NETBOX_HOST} -le 253 && $NETBOX_HOST =~ ^$label(\.$label)+$ ]] ||
            die 'Indiquer une IPv4 ou un FQDN DNS en minuscules pour NetBox.'
    fi
    for index in "${!ADMIN_CIDRS[@]}"; do
        cidr=${ADMIN_CIDRS[index]}
        [[ $cidr = */* ]] || cidr+=/32
        validate_admin_cidr "$cidr"
        ADMIN_CIDRS[index]=$cidr
    done
    previous_host=
    migrated_config=
    if [[ -f $conf/site.env ]]; then
        IFS= read -r existing_site < "$conf/site.env"
        previous_host=${existing_site#*=}
    fi
    if [[ $previous_host = "$NETBOX_HOST" && -f $conf/configuration.py ]]; then
        configured_host=$(sed -nE "s/^ALLOWED_HOSTS = \\['([a-z0-9.-]+)'\\]$/\\1/p" "$conf/configuration.py")
        if [[ -n $configured_host && $configured_host != *$'\n'* ]]; then
            previous_host=$configured_host
        fi
    fi
    if [[ -n $previous_host && $previous_host != "$NETBOX_HOST" && -f $conf/configuration.py ]]; then
        migrated_config=$(awk -v old="$previous_host" -v new="$NETBOX_HOST" '
            BEGIN {
                q = sprintf("%c", 39)
                host = "ALLOWED_HOSTS = [" q
                csrf = "CSRF_TRUSTED_ORIGINS = [" q "https://"
                end = q "]"
            }
            $0 == host old end || $0 == host new end { print host new end; hosts++; next }
            $0 == csrf old end || $0 == csrf new end { print csrf new end; origins++; next }
            /^[[:space:]]*(ALLOWED_HOSTS|CSRF_TRUSTED_ORIGINS)[[:space:]]*=/ { customized=1 }
            { print }
            END { if (customized || hosts != 1 || origins != 1) exit 1 }
        ' "$conf/configuration.py") || die 'Les paramètres ALLOWED_HOSTS ou CSRF_TRUSTED_ORIGINS ont été personnalisés. Adapter la configuration avant de relancer.'
    fi
    [[ ! -e $data/upgrade.pending ]] || die "Reprise requise : $data/upgrade.pending"
    prepare_host
    if [[ -z $previous_host || $previous_host = "$NETBOX_HOST" ]]; then write_site; fi
    configure_services
    if [[ -L $app/current ]]; then
        if [[ -n $migrated_config ]]; then
            systemctl restart netbox-managed-web netbox-managed-worker
        else
            systemctl start netbox-managed-web netbox-managed-worker
        fi
        wait_health || die 'Contrôle de santé en échec.'
        log "NetBox $(installed_release) déjà installé."
    else
        target=$(latest_release)
        [[ $target =~ ^v4\.[0-9]+\.[0-9]+$ ]] ||
            die "Dernière version hors de la branche majeure validée par ce script : $target."
        check_space
        deploy "$target"
    fi
    write_site
    exit 0
fi

[[ -f $conf/site.env ]] || die 'Installation requise.'
# Fichier généré et lisible uniquement par root.
source "$conf/site.env"
NETBOX_HOST=${NETBOX_HOST:-${FQDN:?Adresse NetBox manquante dans site.env.}}
[[ ! -e $data/upgrade.pending ]] || die "Reprise requise : $data/upgrade.pending"
old=$(installed_release)
[[ $old =~ $version_re ]] || die 'Version installée invalide.'

case "$task" in
    admin) manage "$app/current" createsuperuser ;;
    health)
        check_health || die 'Contrôle NetBox, worker, PostgreSQL, Redis ou HTTP en échec.'
        check_space
        log "NetBox $old opérationnel."
        ;;
    backup)
        check_space
        backup
        ;;
    maintenance)
        check_space
        backup
        openssl x509 -in "$tls_dir/fullchain.pem" -checkend 1209600 -noout ||
            die 'Le certificat du serveur NetBox expire dans moins de 14 jours.'
        check_health || die 'Contrôle de santé en échec.'
        manage "$app/current" clearsessions
        find "$backups" -mindepth 1 -maxdepth 1 -type d \
            -name '????????T??????Z-??????' -mtime +29 -exec rm -rf -- {} +
        if [[ -e /run/reboot-required ]]; then log 'Debian demande un redémarrage.'; fi
        log 'Maintenance terminée.'
        ;;
    check-update|update|upgrade)
        if [[ $task = upgrade ]]; then
            [[ $# = 2 ]] || die 'Usage : upgrade vX.Y.Z'
            target=$2
        else
            target=$(latest_release)
        fi
        [[ $target =~ $version_re ]] || die 'Version cible invalide.'
        if [[ $target = "$old" ]]; then
            log "NetBox $old est déjà à jour pour cette cible."
            exit 0
        fi
        [[ $(printf '%s\n' "$old" "$target" | sort -V | tail -n 1) = "$target" ]] ||
            die "Retour de $old vers $target refusé."
        log "Version installée : $old. Version disponible : $target."
        [[ $task != check-update ]] || exit 0
        if [[ ${target%.*} != "${old%.*}" && $task = update ]]; then
            log 'Changement de branche à valider manuellement. Recherche de correctifs sur la branche installée.'
            target=$(
                curl -fsS --retry 3 --connect-timeout 10 --max-time 40 \
                    'https://api.github.com/repos/netbox-community/netbox/releases?per_page=100' |
                jq -r --arg branch "${old%.*}." \
                    '.[] | select(.draft == false and .prerelease == false) |
                     .tag_name | select(startswith($branch)) | select(test("^v[0-9]+[.][0-9]+[.][0-9]+$"))' |
                sort -V | tail -n 1
            )
            if [[ -z $target || $(printf '%s\n' "$old" "$target" | sort -V | tail -n 1) != "$target" || $target = "$old" ]]; then
                log 'Aucun correctif plus récent trouvé sur la branche installée.'
                exit 0
            fi
            log "Correctif retenu : $target."
        fi
        [[ ${target%%.*} = "${old%%.*}" ]] ||
            die 'Changement de version majeure hors du périmètre de ce script.'
        [[ $task != update || ! -e $conf/pause-auto-update ]] ||
            die 'Les mises à jour automatiques sont suspendues.'
        check_health || die 'Contrôle préalable en échec.'
        check_space
        deploy "$target" "$old"
        ;;
    *) usage; exit 2 ;;
esac
