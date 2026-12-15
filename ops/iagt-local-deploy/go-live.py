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
import tarfile
import tempfile
from urllib.parse import urlsplit
from uuid import UUID
import warnings

IAGT = "60d4c3dc0f6ef720107b2c2c0dbe79c034291197"
IMAGE_ID = "sha256:f682d5ccbed11d304a2c06975e9a8975e786e6facccae406a12c2fc9f2c93276"
SECRETS = {name: "/srv/infra/secrets/iamgodtranslator-" + name.replace("_", "-")
           for name in ("admin_password", "admin_session_secret")}
DATABASE_ENTRYPOINT = 'IFS= read -r DATABASE_URL < /run/secrets/iagt_database_url || test -n "$DATABASE_URL"; test -n "$DATABASE_URL"; export DATABASE_URL; exec "$@"'
DOCKER = ["docker", "--host", "unix:///var/run/docker.sock"]
OWNER_DIRECTORY = Path("/run/iagt-owner")
OWNER_SOCKET = str(OWNER_DIRECTORY / "app.sock")
OWNER_FILE = "/run/secrets/iagt_owner_allowlist"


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


def pg_check(plan, *, rollback=False):
    pg = plan["postgres"]
    for key in ("database", "schema", "app_role"):
        require(re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", pg[key]), "Invalid PostgreSQL database, schema, or role.")
    require(hash_id(pg["container_id"]), "Pin the full existing PostgreSQL container ID.")
    owner_release = plan.get("mode") == "owner"
    startup = "" if owner_release and not rollback else "has_database_privilege(oid, current_database(), 'CREATE') AND "
    version = ", current_setting('server_version_num')::int / 10000" if owner_release else ""
    query = (f"SELECT system_identifier::text, current_database(){version} FROM pg_control_system(); "
             f"SELECT {startup}has_schema_privilege(oid, to_regnamespace('{pg['schema']}'), 'USAGE') "
             f"AND has_schema_privilege(oid, to_regnamespace('{pg['schema']}'), 'CREATE') "
             f"AND rolcanlogin AND NOT rolsuper FROM pg_roles WHERE rolname = '{pg['app_role']}';")
    if owner_release:
        owner_id = read_owner(plan)["user_id"]
        query += (f"SELECT count(*) FROM \"{pg['schema']}\".user_profiles "
                  f"WHERE user_id = '{owner_id}' AND role IN ('user','translator','admin');")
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
    expected = [f'{pg["system_id"]}|{pg["database"]}' + ("|18" if owner_release else ""), "t"]
    if owner_release:
        expected.append("1")
    require(actual == expected,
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
        approved = plan.get("_store_id", spec["images"][service]) if stage == "deploy" else spec["images"][service]
        require(image["Id"] == approved, "Local image differs from the independently verified image ID.")
        if stage == "deploy":
            owner_release = plan.get("mode") == "owner"
            expected_id = plan.get("_store_id", plan["image_id"]) if owner_release else IMAGE_ID
            require(image["Id"] == expected_id and image["Os"] == "linux" and image["Architecture"] == "amd64",
                    "Candidate is not the qualified Linux/AMD64 image.")
            if owner_release:
                labels = image["Config"].get("Labels") or {}
                require(labels.get("org.opencontainers.image.revision") == plan["release"]
                        and labels.get("org.iagt.git-tree") == plan["tree"], "Image source or tree differs.")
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

    owner_release = plan.get("mode") == "owner"
    require(env.get("RENDER_GIT_COMMIT") == (plan["release"] if owner_release else IAGT)
            and env.get("TRANSLATION_AUTOSTART") == "false",
            "IAGT must report the qualified commit and disable automatic translation.")
    require(not any(env.get(key) for key in ("ADMIN_PASSWORD", "ADMIN_SESSION_SECRET", "DATABASE_URL")),
            "Use the protected mounts without environment overrides.")
    if owner_release:
        check_owner_settings(plan, service, env, secret_file)
        if plan.get("provider_credential_file"):
            import owner_operator
            require(not env.get("OPENAI_API_KEY") and
                    secret_file("iagt_openai_api_key") == plan["provider_credential_file"],
                    "Pin the protected read-only provider credential mount.")
            try:
                owner_operator.protected_credential(plan["provider_credential_file"])
            except owner_operator.Refused as error:
                raise Stop(str(error)) from None
    else:
        require(all(secret_file(key) == path for key, path in SECRETS.items()), "Restore the existing administrator mounts.")
    target = secret_file("iagt_database_url")
    require(target == plan["database_url_file"], "Database URL mount differs from the plan.")
    require(all(stat.S_ISREG(meta.st_mode) and meta.st_size and not meta.st_mode & 0o007
                for meta in (Path(path).lstat() for path in ((target,) if owner_release else (*SECRETS.values(), target)))),
            "A required credential file is empty, missing or lacks protection.")
    entrypoint = service.get("entrypoint") or []
    require(len(entrypoint) == 4 and entrypoint[:2] == ["/bin/sh", "-ec"] and entrypoint[3] == "iagt-start"
            and entrypoint[2].replace("$$", "$") == DATABASE_ENTRYPOINT,
            "Expected the qualified application launch wrapper for the protected database URL.")
    require(isinstance(service.get("command"), list) and len(service["command"]) > 0,
            "Pin the observed application command.")
    if not owner_release:
        for address in (env.get("FORWARDED_ALLOW_IPS") or "").split(","):
            try:
                ipaddress.ip_address(address)
            except ValueError:
                raise Stop("Pin exact trusted proxy IPs for HTTPS cookie recognition.") from None
    value = Path(target).read_text().strip()
    require(not value.startswith("postgresql+"), "IAGT requires a libpq-compatible database URL.")
    pg_dsn(value, plan["postgres"], env.get("DB_SCHEMA") or "godtranslator_v10")
    pg_network(plan, service, model)
    if plan.get("provider_credential_file"):
        require(any(config.get("name") == "iagt-egress" and config.get("external")
                    for key, config in model["networks"].items() if key in service["networks"]),
                "Use the approved external iagt-egress network in the translation overlay.")


def unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "Duplicate JSON field.")
    return result


def read_owner(plan):
    path = Path(absolute_file(plan["allowlist_file"]))
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_size <= 4096 and not info.st_mode & 0o007,
                "The owner allowlist must be a protected regular file.")
        data = stream.read(4097)
    require(hashlib.sha256(data).hexdigest() == plan["allowlist_sha256"], "Owner mapping digest differs.")
    result = json.loads(data, object_pairs_hook=unique_object)
    require(isinstance(result, dict) and set(result) == {"login", "user_id"}
            and str(UUID(result["user_id"])) == result["user_id"]
            and re.fullmatch(r"[A-Za-z0-9.!#$%&'*+_~^\/=-]+@[A-Za-z0-9.-]+", result["login"])
            and len(result["login"]) <= 254, "Allowlist must pin one existing owner login and UUID.")
    return result


def serve_identity():
    pid = int(run(["systemctl", "show", "tailscaled.service", "--property=MainPID", "--value"], "tailscaled identity"))
    require(pid > 1, "No running tailscaled systemd service.")
    name, _, fields = Path(f"/proc/{pid}/stat").read_text(encoding="ascii").rpartition(")")
    require(name.split("(", 1)[1] == "tailscaled" and Path(f"/proc/{pid}/status").stat().st_uid == 0,
            "This deployment expects the root-owned tailscaled process.")
    return pid, int(fields.split()[19])


def check_owner_settings(plan, service, env, secret_file):
    require(not service.get("ports") and service.get("pid") == "host" and service.get("read_only") is True
            and service.get("user") == "10000:10000" and "ALL" in (service.get("cap_drop") or [])
            and not service.get("cap_add") and "no-new-privileges:true" in (service.get("security_opt") or [])
            and service.get("command") == ["python", "-m", "app.owner_server"],
            "Owner mode requires no TCP publishing, a hardened non-root container and the peer-checked launcher.")
    require(env.get("IAGT_AUTH_MODE") == "owner" and env.get("APP_ENV") == "production"
            and env.get("AUTH_ENABLED") == "true" and env.get("IAGT_OWNER_ORIGIN") == plan["origin"]
            and env.get("IAGT_OWNER_SOCKET") == OWNER_SOCKET and env.get("IAGT_OWNER_ALLOWLIST") == OWNER_FILE
            and env.get("GT_TEST_AUTH_ENABLED") in {None, "", "false"} and env.get("IAGT_SERVE_UID") == "0",
            "Resolved owner mode settings differ from the approved private deployment.")
    pid, start = serve_identity()
    require(env.get("IAGT_SERVE_PID") == str(pid) and env.get("IAGT_SERVE_START_TICKS") == str(start),
            "The configured tailscaled PID/start time differs from the live service.")
    entries = [entry for entry in service.get("volumes") or [] if entry.get("target") == str(OWNER_DIRECTORY)]
    require(len(entries) == 1 and entries[0].get("type") == "bind" and entries[0].get("source") == str(OWNER_DIRECTORY)
            and not entries[0].get("read_only"), "Mount the private host socket directory at the identical container path.")
    metadata = OWNER_DIRECTORY.lstat()
    require(stat.S_ISDIR(metadata.st_mode) and metadata.st_uid == 10000 and stat.S_IMODE(metadata.st_mode) == 0o700,
            "Owner socket directory ownership or mode differs.")
    require(secret_file("iagt_owner_allowlist") == plan["allowlist_file"], "Owner allowlist mount differs.")
    read_owner(plan)


def owner_route(plan, action):
    status = json.loads(run(["tailscale", "serve", "status", "--json"], "Serve route check"))
    origin = urlsplit(plan["origin"])
    port = origin.port or 443
    require(origin.scheme == "https" and not (status.get("AllowFunnel") or {}), "Serve must be private HTTPS.")
    chosen = f"{origin.hostname}:{port}"
    handlers = status["Web"][chosen]["Handlers"]
    require(set(handlers) == {"/"} and status["TCP"][str(port)].get("HTTPS") is True,
            "The approved host must have one HTTPS root handler.")
    actual = handlers["/"].get("Proxy")
    prior = plan["prior_serve_proxy"]
    desired = "unix:" + OWNER_SOCKET
    allowed = {prior, desired} if action == "Check" else {prior if action == "Rollback" else desired}
    require(actual in allowed, "The real Serve upstream is outside the approved cutover state.")
    occurrences = [(host,path) for host, web in status["Web"].items()
                   for path, handler in web.get("Handlers", {}).items() if handler.get("Proxy") == desired]
    require(occurrences == ([(chosen,"/")] if actual == desired else []), "An alternate Serve route targets the owner socket.")


def current_ids(plan, command, spec):
    ids = []
    for name in plan["services"]:
        identifier = run([*command, "ps", "-q", name], "Compose running service")
        item = inspect_container(identifier)
        state = item["State"]
        expected = plan.get("_store_ids", [spec["images"][name]]) if spec is plan["deploy"] else [spec["images"][name]]
        require(state["Running"] and item["Image"] in expected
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
    old_command = load_compose(plan, "rollback")
    require(set(plan["previous_ids"]) == set(plan["services"]), "Every service needs a witnessed previous container.")
    for name, identifier in plan["previous_ids"].items():
        previous = inspect_container(identifier)
        labels = previous["Config"]["Labels"]
        if plan.get("mode") == "owner":
            require(run([*old_command, "ps", "--all", "-q", name], "Current Compose service") == identifier,
                    "The current service ID differs from the approved incumbent.")
        require(labels.get("com.docker.compose.project") == plan["project"]
                and labels.get("com.docker.compose.service") == name
                and previous["Image"] == plan["rollback"]["images"][name],
                "Existing topology or rollback image differs from the plan.")
    receipts = ["backup_receipt", "restore_receipt", "data_authority_receipt", "rollback_receipt", "image_receipt"]
    if plan.get("mode") == "owner":
        receipts += ["ingress_receipt", "staged_test_receipt"]
        for identifier in run([*DOCKER, "ps", "-q", "--no-trunc"], "Serving instance inventory").splitlines():
            if identifier in plan["previous_ids"].values():
                continue
            candidate = inspect_container(identifier)
            labels = candidate["Config"].get("Labels") or {}
            sibling = (labels.get("com.docker.compose.project") == plan["project"]
                       and labels.get("com.docker.compose.service") in {"app", "warm"})
            require(not sibling and not re.fullmatch(r"/(?:iamgodtranslator|iagt)(?:[-_.](?:app|warm|web|primary))?",
                                                     candidate["Name"], re.I),
                    "Stop other IAGT instances through the separately approved cutover plan.")
    preflight_evidence(plan, receipts)


def preflight_evidence(plan, receipts):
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


def owner_extension(plan, action):
    import owner_operator

    try:
        if action not in {"Rollback", "RollbackFailed"} or not plan.get("direct"):
            proof = owner_operator.image_metadata(plan, DOCKER, load=action == "ImportImage")
            emit(proof)
            plan["_store_id"] = proof["store_id"]
            plan["_store_ids"] = proof["accepted_image_ids"]
        if action in {"VerifyImage", "ImportImage"}:
            return True
        if plan.get("direct"):
            require(plan["prior_serve_proxy"] == "unix:" + OWNER_SOCKET, "Direct replacement requires the same private route.")
            if action in {"Deploy", "Rollback", "RollbackFailed"}:
                require(plan["rollback_same_database_compatible"] is True
                        and re.fullmatch(r"[a-f0-9]{40}", plan["rollback_expected_commit"])
                        and hash_id(plan["rollback_expected_build"]), "Pin the previous same-database healthy owner release.")
            if action == "Deploy":
                preflight_evidence(plan, ["backup_receipt", "restore_receipt", "data_authority_receipt",
                                          "rollback_receipt", "image_receipt", "ingress_receipt", "staged_test_receipt"])
            pg_check(plan)
            owner_operator.direct_release(sys.modules[__name__], plan, action, plan.get("_store_id"))
            return True
        return False
    except owner_operator.Refused as error:
        raise Stop(str(error)) from None
    except (tarfile.TarError, EOFError):
        raise Stop("Reviewed image archive could not be read.") from None


def main():
    action = sys.argv[1]
    if action == "Inspect":
        inventory()
        if len(sys.argv) > 2 and sys.argv[2] == "owner":
            pid, tick = serve_identity()
            emit({"tailscaled_pid": pid, "tailscaled_start_ticks": tick})
        return
    plan = json.loads(base64.b64decode(sys.argv[2], validate=True).decode("utf-8-sig"), object_pairs_hook=unique_object)
    app = plan["app"]
    owner_release = plan.get("mode") == "owner"
    if owner_release:
        require(app == "iagt" and action in {"Check", "Deploy", "Verify", "Rollback", "RollbackFailed", "VerifyImage", "ImportImage"}
                and re.fullmatch(r"[a-f0-9]{40}", plan["release"])
                and re.fullmatch(r"[a-f0-9]{40}", plan["tree"])
                and re.fullmatch(r"sha256:[a-f0-9]{64}", plan["image_id"]), "Out-of-scope owner release or action.")
        owner_route(plan, "Deploy" if plan.get("direct") else action if action not in {"VerifyImage", "ImportImage"} else "Check")
    else:
        require(app == "iagt" and plan["release"] == IAGT, "Out-of-scope release.")
    require(plan["machine_sha256"] == machine_id() and private_ingress(), "Host identity or private ingress check failed.")
    if owner_release and (plan.get("archive_path") or plan.get("direct") or action in {"VerifyImage", "ImportImage"}):
        if owner_extension(plan, action):
            return
    require(action != "RollbackFailed", "Immediate recovery is only available for direct replacements.")
    services = plan["services"]
    require(services in (["app"], ["warm"]),
            "Application service set differs from the workflow.")
    require(all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name) for name in services)
            and re.fullmatch(r"[a-z0-9][a-z0-9_-]*", plan["project"]), "Invalid Compose identifier.")
    if action == "Rollback":
        require(plan["rollback_same_database_compatible"] is True,
                "Container rollback incompatible. Use the approved recovery and write-reconciliation procedure.")
        pg_check(plan, rollback=True)
        old = load_compose(plan, "rollback")
        if owner_release:
            for service in services:
                identifier = run([*old, "ps", "--all", "-q", service], "Locate approved rollback service")
                current = inspect_container(identifier)
                expected = {*plan.get("_store_ids", [plan["deploy"]["images"][service]]), plan["rollback"]["images"][service]}
                require(current["Image"] in expected,
                        "Unexpected serving image. Stop for local review.")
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
