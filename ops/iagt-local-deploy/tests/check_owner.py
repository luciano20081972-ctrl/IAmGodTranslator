"""Read-only overlay and deployment guard tests with synthetic metadata."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("operator", BASE / "go-live.py")
operator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(operator)
HOST = "fixture.owner.ts.net"
ORIGIN = "https://" + HOST


class GuardTests(unittest.TestCase):
    def test_serve_route_cutover_and_rollback(self):
        plan = {"origin":ORIGIN, "prior_serve_proxy":"http://127.0.0.1:8100"}
        status = {"TCP":{"443":{"HTTPS":True}}, "Web":{HOST+":443":{"Handlers":{
            "/":{"Proxy":plan["prior_serve_proxy"]}}}}}
        with patch.object(operator, "run", side_effect=lambda *args: json.dumps(status)):
            operator.owner_route(plan,"Check")
            operator.owner_route(plan,"Rollback")
            with self.assertRaises(operator.Stop):
                operator.owner_route(plan,"Deploy")
            status["Web"][HOST+":443"]["Handlers"]["/"]["Proxy"] = "unix:" + operator.OWNER_SOCKET
            operator.owner_route(plan,"Deploy")
            with self.assertRaises(operator.Stop):
                operator.owner_route(plan,"Rollback")
            status["Web"]["alternate.ts.net:443"]={"Handlers":{"/":{"Proxy":"unix:"+operator.OWNER_SOCKET}}}
            with self.assertRaises(operator.Stop):
                operator.owner_route(plan,"Deploy")
            status["AllowFunnel"]={HOST+":443":True}
            with self.assertRaisesRegex(operator.Stop,"private HTTPS"):
                operator.owner_route(plan,"Deploy")

    def test_actual_compose_drops_old_tcp_port_and_protects_socket(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            base=root/"compose.yml"
            base.write_text("services:\n  app:\n    image: old\n    ports: ['0.0.0.0:8000:8000']\n  warm:\n    image: old\n")
            dsn=root/"dsn"
            dsn.write_text("postgresql://app_role@db/fixture")
            dsn.chmod(0o600)
            allow=root/"owner.json"
            data=b'{"login":"owner@example.invalid","user_id":"11111111-1111-4111-8111-111111111111"}'
            allow.write_bytes(data)
            allow.chmod(0o600)
            release="a"*40
            env=dict(os.environ,IAGT_OWNER_RELEASE=release,IAGT_OWNER_IMAGE="new",IAGT_OWNER_ORIGIN=ORIGIN,
                     IAGT_SERVE_PID="10",IAGT_SERVE_START_TICKS="123",IAGT_LOCAL_DB_URL_FILE=str(dsn),
                     IAGT_OWNER_ALLOWLIST_FILE=str(allow),IAGT_WARM_SCHEMA="fixture",IAGT_LOCAL_SCHEMA="fixture")
            resolved=json.loads(subprocess.check_output(["docker","compose","-f",str(base),"-f",
                                str(BASE/"compose.private-owner.yaml"),"config","--format","json"],env=env))
            plan={"mode":"owner","release":release,"origin":ORIGIN,"allowlist_file":str(allow),
                  "allowlist_sha256":hashlib.sha256(data).hexdigest(),"database_url_file":str(dsn),
                  "postgres":{"hostname":"db","port":5432,"database":"fixture","schema":"fixture",
                              "app_role":"app_role","container_id":"a"*64}}
            lstat=Path.lstat
            def metadata(path):
                if path == operator.OWNER_DIRECTORY:
                    return SimpleNamespace(st_uid=10000,st_mode=0o40700)
                return lstat(path)
            with patch.object(operator,"serve_identity",return_value=(10,123)), patch.object(
                 operator,"inspect_container",return_value={"NetworkSettings":{"Networks":{
                 resolved["networks"]["default"]["name"]:{"Aliases":["db"]}}}}), patch.object(Path,"lstat",metadata):
                for service in ("app","warm"):
                    operator.check_settings(plan,resolved["services"][service],resolved,service)
                settings=resolved["services"]["app"]
                settings["ports"]=[{"host_ip":"127.0.0.1"}]
                with self.assertRaises(operator.Stop):
                    operator.check_settings(plan,settings,resolved,"app")
            tampered=data.replace(b"owner@",b"other@")
            allow.write_bytes(tampered)
            with self.assertRaisesRegex(operator.Stop,"digest differs"):
                operator.read_owner(plan)
            duplicate=data.replace(b'{"login"',b'{"login":"second@example.invalid","login"')
            allow.write_bytes(duplicate)
            with self.assertRaisesRegex(operator.Stop,"Duplicate"):
                operator.read_owner({**plan,"allowlist_sha256":hashlib.sha256(duplicate).hexdigest()})


if __name__ == "__main__":
    unittest.main(verbosity=2)
