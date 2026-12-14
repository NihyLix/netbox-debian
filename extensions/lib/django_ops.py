"""Exécuté avec le Python et l'identité système NetBox. Protocole JSON sur stdin."""

import json
import os
import sys
import uuid
from pathlib import Path

from common import CURRENT, Failure, canonical, require

sys.path.insert(0, str(Path(os.environ.get("NB_RELEASE", CURRENT)) / "netbox"))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "netbox.settings")
import django

django.setup()
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import connection, transaction
from users.models import ObjectPermission, Token

SERVICE = "svc-netbox-inventory"
PERM = "netbox-integrations / lectures"
MODELS = (
    "virtualization.virtualmachine",
    "netbox_proxbox.proxboxpluginsettings",
    "netbox_proxbox.netboxendpoint",
    "netbox_proxbox.proxmoxendpoint",
    "netbox_proxbox.fastapiendpoint",
)


def account(p):
    with transaction.atomic():
        u, new = get_user_model().objects.get_or_create(username=SERVICE)
        q, _ = ObjectPermission.objects.get_or_create(
            name=PERM,
            defaults={"actions": ["view"], "description": "Managed by netbox-integrations"},
        )
        require(
            (new or u.tokens.filter(description=PERM).exists())
            and not u.is_superuser
            and not u.groups.exists()
            and not u.user_permissions.exists()
            and not u.object_permissions.exclude(pk=q.pk).exists(),
            "Compte de service existant divergent",
        )
        require(
            q.description == "Managed by netbox-integrations"
            and q.actions == ["view"]
            and not q.constraints
            and q.enabled
            and not q.groups.exists()
            and not q.users.exclude(pk=u.pk).exists(),
            "Permission homonyme ou partagée",
        )
        if new:
            u.set_unusable_password()
            u.save(update_fields=["password"])
        if p.get("reactivate") and not u.is_active:
            u.is_active = True
            u.save(update_fields=["is_active"])
        types = {ContentType.objects.get_for_model(apps.get_model(m)).pk for m in MODELS}
        if set(q.object_types.values_list("pk", flat=True)) != types:
            q.object_types.set(types)
        if not u.object_permissions.filter(pk=q.pk).exists():
            u.object_permissions.add(q)
        t = u.tokens.filter(description=PERM).first()
        if not t:
            t = Token(user=u, description=PERM, version=2, write_enabled=False, token=p["token"])
            t.full_clean()
            t.save()
        require(
            u.is_active
            and not u.has_usable_password()
            and t.v2
            and t.is_active
            and not t.write_enabled
            and t.validate(p["token"])
            and u.tokens.count() == 1,
            "Compte ou jeton inattendu",
        )
        return {"key": t.key}


def settings(p):
    from cryptography.fernet import Fernet
    from netbox_proxbox.models import ProxboxPluginSettings

    with transaction.atomic():
        s = ProxboxPluginSettings.get_solo()
        fields = {f.name for f in s._meta.fields}
        desired = {k: "disabled" for k in fields if k.startswith("sync_mode_")}
        desired.update({k: False for k in fields if k.startswith("overwrite_")})
        desired.update(
            netbox_to_proxmox_enabled=False,
            netbox_to_proxmox_typed_confirmation="",
            apply_destroy_confirmed=False,
            ensure_netbox_objects=False,
            ssrf_protection_enabled=True,
            allow_private_ips=False,
            delete_orphans=False,
            additional_allowed_ip_ranges="\n".join(v + "/32" for v in sorted(set(p["ips"]))),
        )
        require(
            {"sync_mode_vm", "sync_mode_ip_address", "overwrite_vm_tags"} <= desired.keys(),
            "Contrat Proxbox modifié",
        )
        if not s.encryption_key:
            desired["encryption_key"] = Fernet.generate_key().decode()
        changed = [k for k, v in desired.items() if getattr(s, k) != v]
        if changed:
            for k in changed:
                setattr(s, k, desired[k])
            s.full_clean()
            s.save(update_fields=changed)
        return {"changed": len(changed)}


def snapshot():
    prefixes = (
        "dcim_device",
        "dcim_interface",
        "dcim_cable",
        "dcim_macaddress",
        "virtualization_cluster",
        "virtualization_virtualmachine",
        "virtualization_vminterface",
        "virtualization_virtualdisk",
        "ipam_vlan",
        "ipam_prefix",
        "ipam_ipaddress",
        "ipam_vrf",
        "extras_customfield",
        "netbox_topology_views_",
    )
    data = {}
    with transaction.atomic(), connection.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        tables = connection.introspection.table_names(cur)
        for table in sorted(t for t in tables if t.startswith(prefixes)):
            cols = [col.name for col in connection.introspection.get_table_description(cur, table)]
            if "id" not in cols:
                continue
            cur.execute(
                f"SELECT id, md5(to_jsonb(t)::text) FROM {connection.ops.quote_name(table)} t ORDER BY id"
            )
            data[table] = {str(i): h for i, h in cur}
    return data


def run(cmd, p):
    if cmd == "operator":
        actor = get_user_model().objects.get(username=p["operator"], is_active=True)
        require(actor.is_active, "Utilisateur inactif")
        return {}
    if cmd == "rq":
        from django.utils.timezone import now
        from django_rq import get_queue
        from rq import Worker

        queue = get_queue("default")
        return {
            "ready": any(
                "default" in w.queue_names()
                and w.last_heartbeat
                and 0 <= (now() - w.last_heartbeat).total_seconds() < 480
                for w in Worker.all(queue.connection)
            )
        }
    if cmd == "issue":
        from datetime import timedelta

        from django.utils import timezone
        from netaddr import IPNetwork
        from netbox_proxbox.sensitive_data import require_sensitive_data_access

        actor = get_user_model().objects.get(username=p["operator"], is_active=True)
        require_sensitive_data_access(actor)
        require(
            actor.has_perm("netbox_proxbox.change_proxmoxendpoint")
            and actor.has_perm("netbox_proxbox.change_netboxendpoint"),
            "Opérateur non habilité",
        )
        # Compte nominatif existant uniquement. Aucun rôle ajouté à cet utilisateur.
        obj = Token(
            user=actor,
            version=2,
            write_enabled=True,
            allowed_ips=[IPNetwork("127.0.0.1/32")],
            expires=timezone.now() + timedelta(minutes=5),
            description="netbox-integrations ephemeral",
        )
        obj.full_clean()
        obj.save()
        return {"id": obj.pk, "auth": obj.get_auth_header_prefix() + obj.token}
    if cmd == "revoke":
        n, _ = Token.objects.filter(
            pk=p["id"], user__username=p["operator"], description="netbox-integrations ephemeral"
        ).delete()
        require(n >= 1, "Révocation du jeton temporaire à vérifier")
        return {}
    if cmd == "disable":
        get_user_model().objects.filter(username=SERVICE, tokens__description=PERM).update(
            is_active=False
        )
        return {}
    if cmd == "diode-identity":
        u = get_user_model().objects.filter(username="diode").first()
        if u:
            require(
                p["managed"]
                and not u.has_usable_password()
                and not u.is_superuser
                and u.is_active
                and not u.groups.exists(),
                "Identité Diode existante non sûre",
            )
        for label, action in [
            ("Diode ingestion: view for reference resolution", "view"),
            ("Diode ingestion: MAC address create", "add"),
        ]:
            q = ObjectPermission.objects.filter(name=label).first()
            if q:
                require(
                    p["managed"]
                    and u
                    and q.enabled
                    and q.actions == [action]
                    and not q.groups.exists()
                    and not q.users.exclude(pk=u.pk).exists(),
                    "Permission Diode partagée ou désactivée",
                )
        return {}
    if cmd == "plugins":
        from django.conf import settings as ds

        return {
            "version": ds.RELEASE.version,
            "enabled": list(ds.PLUGINS),
            "versions": {
                v.name: str(getattr(v, "version", ""))
                for v in apps.get_app_configs()
                if v.name in ds.PLUGINS
            },
            "loaded": [v.name for v in apps.get_app_configs()],
        }
    if cmd == "account":
        return account(p)
    if cmd == "settings":
        return settings(p)
    if cmd == "snapshot":
        return snapshot()
    if cmd == "inspect":
        from netbox_proxbox.models import FastAPIEndpoint, ProxboxPluginSettings
        from netbox_proxbox.services.backend_key_adoption import (
            backend_key_target_fingerprint,
        )
        from netbox_proxbox.services.connection_authority import (
            approved_connection_allows_secrets,
        )

        s = ProxboxPluginSettings.objects.get(singleton_key="default")
        from netbox_proxbox.background_tasks import automatic_background_tasks_enabled

        require(
            not automatic_background_tasks_enabled()
            and not s.netbox_to_proxmox_enabled
            and not s.apply_destroy_confirmed
            and not s.ensure_netbox_objects
            and not s.delete_orphans
            and s.ssrf_protection_enabled
            and not s.allow_private_ips
            and all(
                not getattr(s, f.name) for f in s._meta.fields if f.name.startswith("overwrite_")
            )
            and all(
                getattr(s, f.name) == "disabled"
                for f in s._meta.fields
                if f.name.startswith("sync_mode_")
            ),
            "Politique de synchronisation modifiée",
        )
        fast = FastAPIEndpoint.objects.get()
        require(approved_connection_allows_secrets(fast), "Autorité FastAPI non confirmée")
        return {"fastapi": backend_key_target_fingerprint(fast)}
    if cmd == "fingerprint":
        from netbox_proxbox.models import FastAPIEndpoint
        from netbox_proxbox.services.backend_key_adoption import (
            backend_key_target_fingerprint,
        )

        return {"fingerprint": backend_key_target_fingerprint(FastAPIEndpoint(**p))}
    if cmd == "push":
        from netbox_proxbox.models import (
            FastAPIEndpoint,
            NetBoxEndpoint,
            ProxmoxEndpoint,
        )
        from netbox_proxbox.views.backend_sync import (
            sync_netbox_endpoint_to_backend,
            sync_proxmox_endpoint_to_backend,
        )

        fast = FastAPIEndpoint.objects.get(pk=p["fast"])
        require(
            fast.domain == "localhost"
            and fast.port == 18800
            and fast.use_https
            and fast.verify_ssl
            and fast.enabled,
            "Cible FastAPI divergente",
        )
        opts = {
            "base_url": "https://localhost:18800",
            "auth_headers": {"X-Proxbox-API-Key": p["key"]},
            "backend_verify_ssl": True,
        }
        for model, pk, func in [
            (NetBoxEndpoint, p["netbox"], sync_netbox_endpoint_to_backend),
            (ProxmoxEndpoint, p["proxmox"], sync_proxmox_endpoint_to_backend),
        ]:
            ok, _, _ = func(model.objects.get(pk=pk), **opts)
            require(ok, f"Publication contrôlée du modèle {model.__name__} refusée")
        return {"registered": True}
    if cmd == "cluster":
        from virtualization.models import Cluster

        q = (
            Cluster.objects.filter(pk=p["id"])
            if p["id"]
            else Cluster.objects.filter(name__iexact=p["name"])
        )
        require(q.count() == 1, "Cluster NetBox absent ou ambigu, renseigner netbox_cluster_id")
        return {"id": q.get().pk}
    if cmd in ("inventory", "inventory21"):
        if cmd == "inventory21":
            from planner import reconcile
        else:
            from inventory import reconcile

        if not p.get("approve") and not p.get("automatic"):
            return reconcile(p)
        from django.test import RequestFactory
        from netbox.context import current_request
        from netbox.context_managers import event_tracking

        req = RequestFactory().post("/")
        req.user = get_user_model().objects.get(username=SERVICE)
        req.id = uuid.uuid4()
        ctx = current_request.set(req)
        try:
            with event_tracking(req):
                return reconcile(p)
        finally:
            current_request.reset(ctx)
    raise Failure("Opération Django inconnue")


if __name__ == "__main__":
    try:
        out = run(sys.argv[1], json.load(sys.stdin))
        print(canonical(out))
    except Exception as exc:
        print(
            str(exc)
            if isinstance(exc, Failure)
            else f"Opération Django refusée ({type(exc).__name__})",
            file=sys.stderr,
        )
        sys.exit(1)
