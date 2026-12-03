"""IAGT-only adaptation of the reviewed Homelab Windows launcher. Site inputs stay local."""
import base64
import getpass
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
import warnings

IAGT = "60d4c3dc0f6ef720107b2c2c0dbe79c034291197"
IMAGE_ID = "sha256:f682d5ccbed11d304a2c06975e9a8975e786e6facccae406a12c2fc9f2c93276"
SECRETS = {name: "/srv/infra/secrets/iamgodtranslator-" + name.replace("_", "-")
           for name in ("admin_password", "admin_session_secret")}
DATABASE_ENTRYPOINT = 'IFS= read -r DATABASE_URL < /run/secrets/iagt_database_url || test -n "$DATABASE_URL"; test -n "$DATABASE_URL"; export DATABASE_URL; exec "$@"'
DOCKER = ["docker", "--host", "unix:///var/run/docker.sock"]


class Stop(Exception):
    pass


def require(condition, message):
    if not condition:
        raise Stop(message)


def run(command, label, timeout=25):
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    require(result.returncode == 0, f"{label} failed (exit {result.returncode}). Inspect locally.")
    return result.stdout.strip()


def emit(value):
    print(json.dumps(value, sort_keys=True), flush=True)


def hash_id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)


def machine_id():
    return hashlib.sha256(Path("/etc/machine-id").read_bytes()).hexdigest()


def private_ingress():
    value = json.loads(run(["tailscale", "funnel", "status", "--json"], "Funnel status"))
    return isinstance(value, dict) and not any((value.get("AllowFunnel") or {}).values())


def inspect_container(identifier):
    require(hash_id(identifier), "A full witnessed Docker container ID is required.")
    return json.loads(run([*DOCKER, "container", "inspect", identifier], "Container inspection"))[0]


def resources():
    rows = Path("/proc/meminfo").read_text().splitlines()
    memory = next(int(row.split()[1]) // 1024 for row in rows if row.startswith("MemAvailable:"))
    emit({"available_memory_mib": memory, "load_average": os.getloadavg()})
    return memory


def inventory():
    emit({"ubuntu_machine_sha256": machine_id(), "funnel_disabled": private_ingress()})
    resources()
    for identifier in run([*DOCKER, "ps", "-aq", "--no-trunc"], "Container inventory").splitlines():
        item = inspect_container(identifier)
        config = item["Config"]
        labels = config.get("Labels") or {}
        project = labels.get("com.docker.compose.project", "")
        if not re.search(r"iamgodtranslator|iagt",
                         item["Name"] + " " + project, re.I):
            continue
        env = dict(line.split("=", 1) for line in config.get("Env") or [] if "=" in line)
        database = urlsplit(env.get("DATABASE_URL", ""))
        emit({"id": identifier, "name": item["Name"], "image": item["Image"], "project": project,
              "service": labels.get("com.docker.compose.service"),
              "compose_files": labels.get("com.docker.compose.project.config_files"),
              "compose_directory": labels.get("com.docker.compose.project.working_dir"),
              "status": item["State"]["Status"], "restarts": item["RestartCount"],
              "health": (item["State"].get("Health") or {}).get("Status"),
              "restart_policy": item["HostConfig"]["RestartPolicy"]["Name"],
              "mounts": [{key: entry[key] for key in ("Source","Destination","RW")} for entry in item["Mounts"]],
              "iagt_database_kind": "supabase" if "supabase" in (database.hostname or "") else database.scheme,
              "admin_env_present": [key for key in ("ADMIN_PASSWORD","ADMIN_SESSION_SECRET") if env.get(key)]})


def absolute_file(value):
    require(isinstance(value, str) and value.startswith("/") and Path(value).is_file(),
            "Approved configuration file is unavailable.")
    return value


def pg_check(plan):
    pg = plan["postgres"]
    for key in ("database", "schema", "app_role"):
        require(re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", pg[key]), "Invalid PostgreSQL database, schema, or role.")
    require(hash_id(pg["container_id"]), "Pin the full existing PostgreSQL container ID.")
    query = (f"SELECT system_identifier::text, current_database() FROM pg_control_system(); "
             f"SELECT has_database_privilege(oid, current_database(), 'CREATE') "
             f"AND has_schema_privilege(oid, to_regnamespace('{pg['schema']}'), 'USAGE') "
             f"AND has_schema_privilege(oid, to_regnamespace('{pg['schema']}'), 'CREATE') "
             f"AND rolcanlogin AND NOT rolsuper FROM pg_roles WHERE rolname = '{pg['app_role']}';")
    if pg.get("inspection_password_file"):
        path = pg["inspection_password_file"]
        require(re.fullmatch(r"/[a-zA-Z0-9_./-]+", path) and ".." not in Path(path).parts,
                "Invalid protected PostgreSQL-container password file.")
        # Password stays in the PostgreSQL container's process environment.
        prefix = ["sh", "-c", 'export PGPASSWORD="$(cat "$1")" && test -n "$PGPASSWORD" && shift && exec "$@"',
                  "sh", path]
    else:
        prefix = []
    actual = run([*DOCKER, "exec", "--user", "postgres", pg["container_id"], *prefix, "psql", "-X", "-w",
                  "-v", "ON_ERROR_STOP=1", "-At", "-U", "homelab_admin", "-d", pg["database"], "-c", query],
                 "Read-only local PostgreSQL identity check").splitlines()
    require(actual == [f'{pg["system_id"]}|{pg["database"]}', "t"],
            "PostgreSQL identity, schema, or the qualified startup privileges differ.")


def pg_dsn(value, pg, schema):
    parsed = urlsplit(value)
    require(parsed.scheme in {"postgres", "postgresql", "postgresql+psycopg"}
            and parsed.hostname == pg["hostname"] and (parsed.port or 5432) == pg["port"]
            and parsed.username == pg["app_role"]
            and parsed.path == "/" + pg["database"] and schema == pg["schema"] and (not parsed.query or parsed.query in {"sslmode=prefer", "sslmode=require", "sslmode=verify-full", "sslmode=disable"}),
            "Application DSN differs from the approved local PostgreSQL target.")


def pg_network(plan, service, model):
    pg = plan["postgres"]
    names = {config["name"] for name, config in model["networks"].items()
             if name in (service.get("networks") or {})}
    database = inspect_container(pg["container_id"])
    matches = [name for name, config in database["NetworkSettings"]["Networks"].items()
               if name in names and pg["hostname"] in (config.get("Aliases") or []) + (config.get("DNSNames") or [])]
    require(len(matches) == 1, "Database destination must be an observed alias on one shared Docker network.")


def load_compose(plan, stage):
    spec = plan[stage]
    directory = spec["directory"]
    require(directory.startswith("/") and Path(directory).is_dir(), "Approved Compose directory is unavailable.")
    command = [*DOCKER, "compose", "--project-name", plan["project"], "--project-directory", directory]
    for source in spec["files"]:
        command.extend(["-f", absolute_file(source)])
    if spec.get("env_file"):
        command.extend(["--env-file", absolute_file(spec["env_file"])])
    model = json.loads(run([*command, "config", "--format", "json"], "Compose configuration check"))
    digest = hashlib.sha256(json.dumps(model, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if digest != spec["config_sha256"]:
        emit({"stage": stage, "observed_compose_sha256": digest})
        raise Stop("Resolved Compose digest differs. Review the configuration before accepting its digest.")
    for service in plan["services"]:
        settings = model["services"][service]
        image = json.loads(run([*DOCKER, "image", "inspect", "--", settings["image"]], "Local image inspection"))[0]
        require(image["Id"] == spec["images"][service], "Local image differs from the approved image ID.")
        if stage == "deploy":
            require(image["Id"] == IMAGE_ID and image["Os"] == "linux" and image["Architecture"] == "amd64",
                    "Candidate is not the qualified Linux/AMD64 image.")
            check_settings(plan, settings, model, service)
    return command


def check_settings(plan, service, model, name):
    require(not service.get("privileged") and service.get("network_mode") != "host"
            and service.get("scale", 1) == 1 and (service.get("deploy") or {}).get("replicas", 1) == 1
            and all(port.get("host_ip") in {"127.0.0.1","::1"} for port in service.get("ports") or []),
            "Only one unprivileged instance per service with private bindings is supported.")
    env = service.get("environment") or {}
    secret_files = {entry.get("target") or entry["source"]: model["secrets"][entry["source"]].get("file")
                    for entry in service.get("secrets") or []}
    secret_files.update({entry["target"]: entry["source"] for entry in service.get("volumes") or []
                         if entry.get("type") == "bind" and entry.get("read_only")})

    def secret_file(key):
        return secret_files.get(key) or secret_files.get("/run/secrets/" + key)

    require(env.get("RENDER_GIT_COMMIT") == IAGT and env.get("TRANSLATION_AUTOSTART") == "false",
            "IAGT must report the qualified commit and disable automatic translation.")
    require(not any(env.get(key) for key in ("ADMIN_PASSWORD", "ADMIN_SESSION_SECRET", "DATABASE_URL")),
            "Use the protected mounts without environment overrides.")
    require(all(secret_file(key) == path for key, path in SECRETS.items()), "Restore the existing administrator mounts.")
    target = secret_file("iagt_database_url")
    require(target == plan["database_url_file"], "Database URL mount differs from the plan.")
    require(all(stat.S_ISREG(meta.st_mode) and meta.st_size and not meta.st_mode & 0o007
                for meta in (Path(path).lstat() for path in (*SECRETS.values(), target))),
            "A required credential file is empty, missing or lacks protection.")
    entrypoint = service.get("entrypoint") or []
    require(len(entrypoint) == 4 and entrypoint[:2] == ["/bin/sh", "-ec"] and entrypoint[3] == "iagt-start"
            and entrypoint[2].replace("$$", "$") == DATABASE_ENTRYPOINT,
            "Expected the qualified application launch wrapper for the protected database URL.")
    require(isinstance(service.get("command"), list) and len(service["command"]) > 0,
            "Pin the observed application command.")
    for address in (env.get("FORWARDED_ALLOW_IPS") or "").split(","):
        try:
            ipaddress.ip_address(address)
        except ValueError:
            raise Stop("Pin exact trusted proxy IPs for HTTPS cookie recognition.") from None
    value = Path(target).read_text().strip()
    require(not value.startswith("postgresql+"), "IAGT requires a libpq-compatible database URL.")
    pg_dsn(value, plan["postgres"], env.get("DB_SCHEMA") or "godtranslator_v10")
    pg_network(plan, service, model)


def current_ids(plan, command, spec):
    ids = []
    for name in plan["services"]:
        identifier = run([*command, "ps", "-q", name], "Compose running service")
        item = inspect_container(identifier)
        state = item["State"]
        require(state["Running"] and item["Image"] == spec["images"][name]
                and (state.get("Health") or {}).get("Status", "healthy") == "healthy",
                "A service failed the image, running, or container-health check.")
        ids.append(identifier)
    emit({"active_service_ids": dict(zip(plan["services"], ids))})
    return set(ids)


def verify(plan, command):
    pg_check(plan)
    return current_ids(plan, command, plan["deploy"])


def reset():
    target = Path(SECRETS["admin_password"])
    before = target.lstat()
    require(os.isatty(0) and stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and
            before.st_uid == os.geteuid() and not before.st_mode & 0o007,
            "Use the existing secret custodian and a trusted interactive terminal.")
    require(not os.listxattr(target, follow_symlinks=False),
            "Extended attributes require the site's approved credential-management procedure.")
    warnings.simplefilter("error", getpass.GetPassWarning)
    password = getpass.getpass("New IAGT administrator password: ")
    require(16 <= len(password) <= 128 and password.isascii() and password.isprintable(),
            "Use 16–128 printable ASCII characters.")
    require(getpass.getpass("Confirm new password: ") == password, "Password confirmation failed.")
    fd, name = tempfile.mkstemp(dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            os.fchown(stream.fileno(), before.st_uid, before.st_gid)
            os.fchmod(stream.fileno(), stat.S_IMODE(before.st_mode))
            stream.write(password + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        require(target.lstat() == before, "Administrator secret file changed during confirmation.")
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)
    print("Administrator secret changed. The next container recreation binds the new file.", flush=True)


def rollout(command, services):
    run([*command, "up", "-d", "--no-deps", "--no-build", "--pull", "never",
         "--force-recreate", "--wait", "--wait-timeout", "90", *services], "Approved Compose update", timeout=130)


def preflight(plan):
    pg_check(plan)
    load_compose(plan, "rollback")
    require(set(plan["previous_ids"]) == set(plan["services"]), "Every service needs a witnessed previous container.")
    for name, identifier in plan["previous_ids"].items():
        previous = inspect_container(identifier)
        labels = previous["Config"]["Labels"]
        require(labels.get("com.docker.compose.project") == plan["project"]
                and labels.get("com.docker.compose.service") == name
                and previous["Image"] == plan["rollback"]["images"][name],
                "Existing topology or rollback image differs from the plan.")
    receipts = ["backup_receipt", "restore_receipt", "data_authority_receipt", "rollback_receipt", "image_receipt"]
    require(all(hash_id(plan[key]) and plan[key] != "0" * 64 for key in receipts),
            "Pin all required signed-off operator evidence digests.")
    floor = plan["minimum_memory_mib"]
    require(type(floor) is int and floor > 0 and resources() >= floor, "Available memory below the approved floor.")


def retire(plan, active):
    targets = []
    for target in plan["retire"]:
        identifier = target["id"]
        item = inspect_container(identifier)
        name = item["Name"].lstrip("/")
        pattern = r"iamgodtranslator(?:[-_.][a-z0-9_.-]+)?"
        require(identifier not in active and name == target["name"] and re.fullmatch(pattern, name),
                "Retirement target is active, unknown, or outside the approved application.")
        policy = item["HostConfig"]["RestartPolicy"]["Name"]
        require(policy == target["restart_policy"] and (policy != "always" or target["disable_always_restart"] is True),
                "Restart policy differs or disabling always-restart lacks specific approval.")
        targets.append((identifier, policy))
    for identifier, policy in targets:
        if policy == "always":
            run([*DOCKER, "update", "--restart=no", identifier], "Disable redundant container restart policy")
        run([*DOCKER, "stop", "--time", "25", identifier], "Stop approved redundant container", timeout=40)
        require(not inspect_container(identifier)["State"]["Running"], "Redundant application container still running.")


def main():
    action = sys.argv[1]
    if action == "Inspect":
        inventory()
        return
    plan = json.loads(base64.b64decode(sys.argv[2], validate=True))
    app = plan["app"]
    require(app == "iagt" and plan["release"] == IAGT, "Out-of-scope release.")
    require(plan["machine_sha256"] == machine_id() and private_ingress(), "Host identity or private ingress check failed.")
    services = plan["services"]
    require(services in (["app"], ["warm"]),
            "Application service set differs from the workflow.")
    require(all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name) for name in services)
            and re.fullmatch(r"[a-z0-9][a-z0-9_-]*", plan["project"]), "Invalid Compose identifier.")
    if action == "Rollback":
        require(plan["rollback_same_database_compatible"] is True,
                "Container rollback incompatible. Use the approved recovery and write-reconciliation procedure.")
        pg_check(plan)
        old = load_compose(plan, "rollback")
        rollout(old, services)
        current_ids(plan, old, plan["rollback"])
        return
    command = load_compose(plan, "deploy")
    if action in {"Check", "Deploy", "ResetIagtPassword"}:
        preflight(plan)
    if action == "Check":
        print("Read-only plan checks passed.", flush=True)
    elif action == "ResetIagtPassword":
        require(app == "iagt" and plan["reset_iagt_password"] is True, "Password reset lacks specific approval.")
        reset()
    elif action == "Deploy":
        rollout(command, services)
        verify(plan, command)
    elif action == "Verify":
        verify(plan, command)
    elif action == "Retire":
        retire(plan, verify(plan, command))
        verify(plan, command)
        resources()
    else:
        raise Stop("Unsupported action.")


if __name__ == "__main__":
    try:
        main()
    except Stop as error:
        print(f"Stopped: {error}", file=sys.stderr)
        sys.exit(2)
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError,
            subprocess.TimeoutExpired, getpass.GetPassWarning) as error:
        print(f"Stopped: {type(error).__name__}. Inspect protected site inputs locally.", file=sys.stderr)
        sys.exit(2)
