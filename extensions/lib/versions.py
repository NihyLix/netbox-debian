"""Relevés locaux et qualification conservatrice des nouvelles révisions de maintenance."""

import base64
import hashlib
import json
import re
import subprocess

from common import CURRENT, ETC, ROOT, atomic, canonical, request, require, secure

CACHE = ETC / "patches.json"
SOURCE = "https://api.github.com/repos/netbox-community/netbox/"


def packages():
    result = {}
    for name in (
        "python3",
        "postgresql-17",
        "redis-server",
        "docker-ce",
        "docker.io",
        "docker-compose-plugin",
        "docker-compose",
    ):
        proc = subprocess.run(
            ["apt-cache", "policy", name],
            capture_output=True,
            env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
            text=True,
        )
        for k, v in re.findall(r"^\s+(Installed|Candidate): (\S+)", proc.stdout, re.M):
            result.setdefault(name, {})[k.lower()] = v
    return result


def pins(m):
    installed = {
        "netbox": m.read_version(),
        "services": m.check_stack(),
        "debian": packages(),
        "plugins": m.ep.worker("plugins")["versions"],
    }
    for name, venv in (("app", CURRENT / "venv"), ("api", m.APP / "api")):
        if name == "api" and not (ETC / "active-proxbox").exists():
            continue
        command = [venv / "bin/python", "-m", "pip"]
        m.user("netbox", *command, "check", "--disable-pip-version-check")
        actual = json.loads(
            m.user("netbox", *command, "list", "--format=json", "--disable-pip-version-check")
        )
        installed[name] = {i["name"]: i["version"] for i in actual}
    if (ETC / "active-discovery").exists():
        installed["docker"] = (
            m.execute("docker", "version", "--format", "{{.Server.Version}}").decode().strip()
        )
        installed["compose"] = m.execute("docker", "compose", "version", "--short").decode().strip()
        installed["images"] = (
            m.execute(*m.COMPOSE, "--profile", "discovery", "config", "--images")
            .decode()
            .splitlines()
        )
    return installed


def check_record(matrix, v, rec):
    lock = rec["lock"]
    require(
        re.fullmatch(r"4\.7\.[0-9]+", v)
        and int(v.split(".")[-1]) <= 99
        and lock in matrix
        and re.fullmatch(r"[a-f0-9]{40}", rec["commit"])
        and rec["requirements"] == matrix[lock]["requirements"]
        and (ROOT / f"locks/netbox-{lock}-py313.txt").is_file(),
        "Verrou de maintenance invalide",
    )


def restore_locks(matrix):
    if CACHE.exists():
        for v, rec in json.loads(secure(CACHE)).items():
            if v not in matrix:
                check_record(matrix, v, rec)
                matrix[v] = rec


def qualify(matrix, v, old, save):
    # Même branche, aucune résolution permissive de dépendances.
    if v in matrix:
        return True
    if (
        not re.fullmatch(r"4\.7\.[0-9]{1,2}", v)
        or old.split(".")[:2] != v.split(".")[:2]
        or int(v.split(".")[-1]) <= int(old.split(".")[-1])
    ):
        return False
    tag = "v" + v
    release = request(SOURCE + "releases/tags/" + tag, public=True)
    require(
        release["tag_name"] == tag and release["draft"] is False and release["prerelease"] is False,
        "Publication non stable",
    )
    commit = request(SOURCE + "commits/" + tag, public=True)["sha"]
    require(re.fullmatch(r"[a-f0-9]{40}", commit), "Identifiant de commit invalide")
    file = request(SOURCE + "contents/requirements.txt?ref=" + commit, public=True)
    sha = hashlib.sha256(base64.b64decode(file["content"])).hexdigest()
    lock = next(
        (k for k, x in matrix.items() if not x.get("lock") and x["requirements"] == sha), None
    )
    if not lock:
        return False
    rec = {"commit": commit, "requirements": sha, "lock": lock}
    check_record(matrix, v, rec)
    if save:
        cache = json.loads(secure(CACHE)) if CACHE.exists() else {}
        require(v not in cache or cache[v] == rec, "Tag déjà verrouillé avec un autre commit")
        atomic(CACHE, canonical(cache | {v: rec}))
    matrix[v] = rec
    return True
