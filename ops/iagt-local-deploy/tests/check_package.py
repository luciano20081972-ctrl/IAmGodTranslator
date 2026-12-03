"""Exercise the rollout overlay and launcher with a disposable local configuration."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("operator", ROOT / "go-live.py")
operator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(operator)


def main():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        secret_files = {name: str(root / name) for name in operator.SECRETS}
        database_url = "postgresql://fixture@postgres/iagt_auth_fixture"
        dsn_file = root / "database_url"
        dsn_file.write_text(database_url + "\n")
        dsn_file.chmod(0o600)
        for name in secret_files.values():
            Path(name).write_text("isolated fixture\n")
            Path(name).chmod(0o600)
        base = root / "compose.yml"
        base.write_text("services:\n  app: {image: fixture-old}\n  warm: {image: fixture-old}\n")
        environment = dict(os.environ, IAGT_LOCAL_IMAGE="fixture-qualified",
                           IAGT_INTERNAL_PORT="8000", IAGT_LOCAL_DB_URL_FILE=str(dsn_file),
                           IAGT_ADMIN_PASSWORD_FILE=secret_files["admin_password"],
                           IAGT_ADMIN_SESSION_FILE=secret_files["admin_session_secret"],
                           IAGT_TRUSTED_PROXY_IPS="127.0.0.2", IAGT_LOCAL_SCHEMA="library", IAGT_WARM_SCHEMA="library")
        arguments = ["docker", "compose", "-f", str(base), "-f", str(ROOT / "compose.local-library.yaml"),
                     "config", "--format", "json"]
        missing = dict(environment)
        missing.pop("IAGT_WARM_SCHEMA")
        assert subprocess.run(arguments, env=missing, capture_output=True).returncode != 0
        model = json.loads(subprocess.check_output(arguments, env=environment))
        pg = {"hostname": "postgres", "port":5432, "database":"iagt_auth_fixture",
              "schema":"library", "container_id":"0"*64, "app_role":"fixture"}
        with patch.object(operator, "SECRETS", secret_files), patch.object(operator, "inspect_container", return_value={
            "NetworkSettings":{"Networks":{"default":{"Aliases":["postgres"]},
                                           model["networks"]["default"]["name"]:{"Aliases":["postgres"]}}}
        }):
            for service in model["services"]:
                operator.check_settings({"database_url_file":str(dsn_file), "postgres":pg},
                                        model["services"][service], model, service)
        wrapper = model["services"]["warm"]["entrypoint"][2].replace("$$", "$").replace("/run/secrets/iagt_database_url", str(dsn_file))
        subprocess.run(["/bin/sh", "-ec", wrapper, "iagt-start", "/bin/sh", "-ec",
                        'test "$DATABASE_URL" = "postgresql://fixture@postgres/iagt_auth_fixture"'], check=True)
    shell = os.getenv("TEST_PWSH") or shutil.which("pwsh")
    assert shell, "PowerShell is required to check the Windows launcher"
    command = '$e=$null;$t=$null;[void][System.Management.Automation.Language.Parser]::ParseFile($env:IAGT_LAUNCHER,[ref]$t,[ref]$e); if($e){$e;exit 1}'
    subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", command],
                   env=dict(os.environ, IAGT_LAUNCHER=str(ROOT / "Invoke-ApplicationGoLive.ps1")), check=True)
    print("PASS actual Compose resolution for app and warm, required warm schema, protected-file startup wrapper and PowerShell syntax")


if __name__ == "__main__":
    main()
