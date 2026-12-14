"""Commandes d'inventaire 2.1 et calendrier mutualisé du minuteur V2."""

import csv
import io
import json
import time

import catalog
import endpoints as ep
import timing
from common import DATA, ETC, Failure, atomic, canonical, digest, require, secure

AUTH = ETC / "sync.approved"
REVIEW = DATA / "inventory-review.json"
STATUS = DATA / "inventory-status.json"
PAUSE = ETC / "pause-sync"
REPORT = DATA / "inventory-report.json"
CLOCK = DATA / "inventory-clock.json"


def args(sub):
    a = sub.add_parser("inventory").add_subparsers(dest="action", required=True)
    for op in ("migrate", "validate", "status", "conflicts", "pause", "resume", "revoke"):
        a.add_parser(op)
    q = a.add_parser("preview")
    q.add_argument("--only", help="catégories séparées par une virgule")
    q.add_argument("--format", choices=("summary", "json", "csv"), default="summary")
    for mode in ("apply", "authorize"):
        a.add_parser(mode).add_argument("hash")


def read(path):
    return json.loads(secure(path)) if path.exists() else {}


def early(m, a):
    op = a.action
    if op in ("pause", "resume"):
        if op == "pause":
            atomic(PAUSE, "paused\n")
        else:
            PAUSE.unlink(missing_ok=True)
        return True
    if op == "revoke":
        AUTH.unlink(missing_ok=True)
        m.ctl("disable", "--now", m.PREFIX + "sync.timer")
        return True
    if op in ("status", "conflicts"):
        data = read(STATUS)
        if op == "conflicts":
            report = read(REPORT)
            data = {k: report.get(k, []) for k in ("conflicts", "ignored", "missing")} | dict(
                previous_batches=read(DATA / "inventory-issues.json")
            )
        if op == "status":
            data.update(
                paused=PAUSE.exists(),
                schedule=read(CLOCK),
                authorized=(read(AUTH)["categories"] if advanced() else []),
            )
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return True
    if op in ("migrate", "validate"):
        catalog.site_check()
        c = m.load_config()
        cfg = catalog.migrate() if op == "migrate" else catalog.read()
        catalog.check_sources(cfg)
        if c["discovery_enabled"]:
            from render import policies

            policies(c)
        require(not cfg["diode"] or c["discovery_enabled"], "diode exige discovery_enabled")
        require(not cfg["enabled"] or c["proxbox"], "Inventaire 2.1 intégré à Proxbox")
        print(
            "Configuration locale valide. Catégories activées",
            ", ".join(cfg["enabled"]) or "aucune",
        )
        return True
    return False


def advanced():
    return AUTH.exists() and secure(AUTH).startswith("{")


def categories(allowed, selection=None):
    chosen = set(selection.split(",")) if selection is not None else set(allowed)
    require(
        chosen and chosen <= set(allowed) and chosen <= catalog.CATEGORIES,
        "Catégorie désactivée, inconnue ou liste vide",
    )
    return sorted(chosen)


def stamp(policy, cfg, cats):
    return digest(["inventory-2.1", policy, cfg, sorted(cats)])


def due(auth, cfg, clock, now):
    if now < clock.get("retry", 0):
        return []
    if clock.get("policy") != auth["policy"]:
        return auth["categories"]
    last = clock.get("last", {})
    periods = cfg["minutes"]
    return [k for k in auth["categories"] if now - last.get(k, 0) >= periods[k] * 60]


def counts(result):
    gs = result["guests"]
    nics = [n for g in gs for n in g["nics"].values()]
    ds = result["sources"].get("devices", [])
    decisions = result["changes"]
    obs = result["observations"]
    failed = result.get("failed_jobs", [])
    return dict(
        vm=sum(g["kind"] == "qemu" for g in gs),
        lxc=sum(g["kind"] == "lxc" for g in gs),
        inventoried=len(result["inventoried"]),
        disks=sum(len(g.get("drives", [])) for g in gs),
        interfaces=len(nics),
        addresses=sum(len(n["addresses"]) for n in nics),
        devices=len(ds),
        ports=sum(len(d["ports"]) for d in ds),
        neighbors=len(result["sources"].get("neighbors", [])),
        **{
            cat: sum(x["category"] == cat for x in obs.values())
            for cat in ("vlans", "prefixes", "vrfs")
        },
        conflicts=len(result["conflicts"]),
        ignored=len(result["ignored"]),
        missing=len(result["missing"]),
        existing=len(result["existing"]),
        created=sum("create" in d for d in decisions),
        updated=sum("update" in d for d in decisions),
        failed_jobs=len(failed),
        deleted=0,
        agent_unavailable=sum("Agent invité indisponible" in g["warnings"] for g in gs),
        unreachable=sum("Équipement " in err for err in result["sources"].get("errors", [])),
        source_errors=len(result["sources"].get("errors", [])),
        warnings=sum(len(g["warnings"]) for g in gs),
        authentication_errors=sum("HTTP 401" in x for x in result["conflicts"]),
        permission_errors=sum("HTTP 403" in x for x in result["conflicts"]),
        certificate_errors=sum("TLS" in x for x in result["conflicts"]),
    )


def csv_report(result):
    out = io.StringIO()
    w = csv.writer(out)

    def cell(x):
        x = x if isinstance(x, str) else canonical(x)
        return (
            "'" + x
            if x.lstrip().startswith(("=", "+", "-", "@")) or x.startswith(("\t", "\r", "\n"))
            else x
        )

    w.writerow(["section", "clé", "détail"])
    for col in (
        "categories",
        "guests",
        "observations",
        "existing",
        "changes",
        "conflicts",
        "ignored",
        "missing",
        "digest",
        "policy",
    ):
        rows = result[col]
        rows = (
            rows.items()
            if isinstance(rows, dict)
            else enumerate(rows if isinstance(rows, list) else [rows])
        )
        for k, r in rows:
            w.writerow([col, cell(k), cell(r)])
    return out.getvalue()


def summarize(result, fmt):
    if fmt == "json":
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif fmt == "csv":
        print(csv_report(result), end="")
    else:
        print("Périmètre", ", ".join(result["categories"]))
        for k, n in result["counts"].items():
            print(f"{k:24} {n:6}")
        print("Plan SHA-256", result["digest"])
        print("Politique SHA-256", result["policy"])
        print("Détail privé", REPORT)


def review_issues(m, cfg, clock, now):
    if now - clock.get("review", 0) >= cfg["minutes"]["conflicts"] * 60:
        issues = read(DATA / "inventory-issues.json")
        m.log("Lots à examiner par catégorie " + str(len(issues)))
        atomic(CLOCK, canonical(clock | dict(review=now)))


def run(m, c, a, auto=False):
    now = int(time.time())
    start = time.monotonic()
    op = "auto" if auto else a.action
    clock = read(CLOCK)
    stats = read(STATUS)
    if auto and PAUSE.exists():
        m.log("Inventaire suspendu")
        return
    try:
        require(c["proxbox"], "Proxbox requis pour l'inventaire 2.1")
        cfg = catalog.read()
        if auto:
            auth = read(AUTH)
            require(c["sync"]["enabled"] and auth.get("version") == 21, "Politique 2.1 absente")
            scope = categories(cfg["enabled"], ",".join(auth["categories"]))
            cats = due(auth, cfg, clock, now)
            if not cats:
                review_issues(m, cfg, clock, now)
                return
        elif op == "preview":
            cats = scope = categories(cfg["enabled"], a.only)
        else:
            review = read(REVIEW)
            require(
                0 <= time.time() - review.get("time", 0) <= 900
                and review.get("digest" if op == "apply" else "policy") == a.hash,
                "Empreinte absente, invalide ou expirée",
            )
            cats = scope = categories(cfg["enabled"], ",".join(review["categories"]))
        if op != "preview":
            require(
                not m.GATE.exists() and not PAUSE.exists(),
                "Mise à jour en cours ou synchronisation suspendue",
            )
            m.space(c)
            require(m.recent_backup(), "Sauvegarde vérifiée de moins de 36 h requise")
        secrets = read(ETC / "secrets.json")
        source = {}
        c = dict(
            c,
            limits={k: cfg[k] for k in ("workers", "timeout", "attempts")},
            categories=cats,
            fabric=[],
            host_networks={},
        )
        ep.health(c, secrets, source)
        cluster = source["cluster"]
        bindings, base = ep.inventory_policy(c, cluster)
        policy = stamp(base, cfg, scope)
        if auto:
            require(auth["policy"] == policy, "Politique modifiée, nouvelle revue obligatoire")
        elif op != "preview":
            require(review["policy"] == policy, "Périmètre modifié depuis la prévisualisation")
            if op == "authorize":
                require(c["sync"]["enabled"], "Activer sync.enabled avant de prévisualiser")
                require(not AUTH.exists() or advanced(), "Révoquer d'abord la politique V2")
                atomic(AUTH, canonical(dict(version=21, policy=policy, categories=scope)))
                CLOCK.unlink(missing_ok=True)
                timing.apply(m, c)
                m.log("Politique 2.1 active pour " + ", ".join(scope))
                return
        state = DATA / (
            "owners-" + digest([cluster["name"], bindings["netbox_cluster_id"]]) + ".json"
        )
        diode = []
        errors = []
        if cfg["diode"] and set(cats) & {
            "ip",
            "primary",
            "devices",
            "topology",
            "cables",
            "vlans",
            "prefixes",
        }:
            require(c["discovery_enabled"], "Discovery non activé")
            try:
                diode = m.diode_health(c, secrets, "inventory")
            except (Failure, OSError):
                errors.append("Diode indisponible")
        extra = dict(
            policy=policy,
            states=read(state),
            categories=cats,
            options=cfg,
            now=now,
            diode=diode,
            errors=errors,
        )
        result = ep.batch(
            c, source, bindings, policy, a.hash if op == "apply" else None, auto, extra
        )
        owners = result.pop("states")
        if op != "preview":
            atomic(state, canonical(owners))
        result["counts"] = n = counts(result)
        result["time"] = now
        atomic(REPORT, canonical(result))
        if op == "preview":
            m.log("Prévisualisation " + canonical(n))
            atomic(
                REVIEW,
                canonical({k: result[k] for k in ("policy", "digest", "time", "categories")}),
            )
            summarize(result, a.format)
            return 4 if result["missing"] or result["conflicts"] else 0
        REVIEW.unlink(missing_ok=True)
        partial = bool(n["missing"] or n["conflicts"] or n["unreachable"] or n["agent_unavailable"])
        state_name = (
            ("partial" if result["changes"] else "conflict")
            if partial
            else ("success" if result["changes"] else "unchanged")
        )
        previous = clock.get("last", {}) if clock.get("policy") == policy else {}
        issue_file = DATA / "inventory-issues.json"
        issues = read(issue_file)
        for cat in cats:
            if partial:
                issues[cat] = dict(
                    time=now, batch=cats, conflicts=result["conflicts"], missing=result["missing"]
                )
            else:
                issues.pop(cat, None)
        atomic(issue_file, canonical(issues))
        if auto:
            next_clock = dict(
                policy=policy,
                last=previous | dict.fromkeys(cats, now),
                review=clock.get("review", 0),
            )
            atomic(CLOCK, canonical(next_clock))
            review_issues(m, cfg, next_clock, now)
        for cat in cats:
            stats.setdefault("by_category", {})[cat] = dict(time=now, state=state_name, batch=cats)
        stats.pop("reason", None)
        stats.update(
            time=now,
            state=state_name,
            categories=cats,
            counts=n,
            duration=round(time.monotonic() - start, 3),
        )
        if not partial:
            stats["last_success"] = now
        atomic(STATUS, canonical(stats))
        m.log("Inventaire " + state_name + " " + canonical(n))
        if not auto:
            summarize(result, "summary")
        return 4 if partial else 0
    except Exception as e:
        if auto or op == "apply":
            msg = str(e)
            reason = (
                "authentication"
                if "401" in msg
                else "permission"
                if "403" in msg or "Privilèges" in msg
                else "certificate"
                if any(v in msg for v in ("TLS", "X.509", "certificat"))
                else "transport"
                if any(v in msg for v in ("réseau", "HTTP 50", "429", "indisponible"))
                else "other"
            )
            stats.update(
                time=now,
                state="temporary" if reason == "transport" else "failure",
                last_failure=now,
                reason=reason,
                duration=round(time.monotonic() - start, 3),
            )
            stats[reason + "_errors"] = stats.get(reason + "_errors", 0) + 1
            atomic(STATUS, canonical(stats))
            if auto:
                streak = min(6, clock.get("streak", 0) + 1)
                atomic(
                    CLOCK,
                    canonical(clock | dict(retry=now + 60 * 2 ** (streak - 1), streak=streak)),
                )
        raise
