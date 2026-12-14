"""Contrat CLI du préparateur sur un doublage PVE local sans droits root."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PVE = """#!/usr/bin/python3
import sys,json,os
from pathlib import Path
p=Path(os.environ["LAB_STATE"])
db=json.loads(p.read_text())
args=sys.argv[1:]
def option(key):return args[args.index(key)+1]
op=" ".join(args[:2])
if op=="role list":out=db["roles"]
elif op=="user list":out=db["users"]
elif op=="acl list":out=db["acl"]
elif op=="role add":
    db["roles"].append({"roleid":args[2],"privs":option("--privs").replace(" ",",")})
    out={}
elif op=="user add":
    db["users"].append({"userid":args[2]})
    out={}
elif op=="acl modify":
    kind="user" if "--users" in args else "token"
    db["acl"].append({"type":kind,"ugid":option("--"+kind+"s"),"path":args[2],"roleid":option("--roles"),"propagate":1})
    out={}
elif args[:3]==["user","token","list"]:out=db["tokens"]
elif args[:3]==["user","token","add"]:
    assert option("--privsep")=="1"
    db["tokens"].append({"tokenid":args[4],"privsep":1})
    out={"full-tokenid":args[3]+"!"+args[4],"value":"12345678-0000-0000-0000-000000000000"}
elif args[:3]==["user","token","permissions"]:
    out={"/":{v:1 for v in db["roles"][0]["privs"].split(",")}}
else:raise AssertionError(op)
if "add" in args or "modify" in args:p.write_text(json.dumps(db))
print(json.dumps(out))
"""


@unittest.skipUnless(shutil.which("jq"), "jq requis")
class ProxmoxPreparation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        self.db = self.d / "db.json"
        self.db.write_text(json.dumps({"roles": [], "users": [], "tokens": [], "acl": []}))
        self.output = self.d / "value"
        for name, script in [
            ("pveum", PVE),
            ("pveversion", "#!/bin/sh\necho pve-manager/9.1/test\n"),
            ("logger", "#!/bin/sh\nexit 0\n"),
        ]:
            p = self.d / name
            p.write_text(script)
            p.chmod(0o700)
        # Adapter uniquement les vérifications d’identité, le journal et les chemins du bac à sable.
        data = (ROOT / "bin/prepare-proxmox").read_text()
        data = (
            data.replace("export PATH=/usr", 'export PATH="' + str(self.d) + '":/usr')
            .replace("EUID = 0", "EUID = " + str(os.getuid()))
            .replace('") = 0 ]]', '") = ' + str(os.getuid()) + " ]]")
            .replace("= 0:600", "= " + str(os.getuid()) + ":600")
            .replace("/run/lock/netbox-inventory-pve.lock", str(self.d / "test.lock"))
        )
        self.script = self.d / "test.sh"
        self.script.write_text(data)

    def invoke(self, *args, ok=True):
        result = subprocess.run(
            ["/bin/bash", self.script, "--output", self.output, *args],
            capture_output=True,
            env={"LAB_STATE": str(self.db)},
        )
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        self.assertNotIn(b"12345678-0000-", result.stdout + result.stderr)

    def test_prepare(self):
        initial = self.db.read_text()
        self.invoke("--dry-run")
        self.assertEqual(initial, self.db.read_text())
        self.invoke()
        actual = self.db.read_text()
        self.assertEqual(len(json.loads(actual)["acl"]), 2)
        self.assertEqual(len(json.loads(actual)["tokens"]), 1)
        self.assertIn("VM.GuestAgent.Audit", actual)
        first = self.output.stat().st_mtime_ns
        self.invoke()
        self.assertEqual(actual, self.db.read_text())
        self.assertEqual(first, self.output.stat().st_mtime_ns)
        self.invoke("--no-guest-agent", ok=False)
        self.output.unlink()
        self.invoke(ok=False)
        self.assertEqual(actual, self.db.read_text())

    def test_agent_optional(self):
        self.invoke("--no-guest-agent")
        self.assertNotIn("GuestAgent", self.db.read_text())
