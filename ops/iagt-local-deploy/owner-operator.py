"""Image admission and direct-container support for the existing owner launcher."""

import copy
import gzip
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import tarfile
import time

DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
KEY_TARGET = "/run/secrets/iagt_openai_api_key"
BODY_LIMIT = 2 * 1024 * 1024


class Refused(Exception):
    pass


def require(condition, message):
    if not condition:
        raise Refused(message)


def sha(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def stable_hash(value):
    return sha(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())[7:]


class DigestReader:
    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()

    def read(self, count=-1):
        data = self.stream.read(count)
        self.digest.update(data)
        return data


def archive_parts(stream):
    blobs = {}
    documents = {}
    with tarfile.open(fileobj=stream, mode="r|*") as archive:
        for member in archive:
            if member.isdir():
                continue
            name = member.name.removeprefix("./")
            require(member.isfile() and name not in blobs and len(blobs) < 256,
                    "Archive contains unexpected members.")
            with archive.extractfile(member) as file:
                start = file.peek(2)[:2]
                if start == b"\x1f\x8b":
                    raw = DigestReader(file)
                    with gzip.GzipFile(fileobj=raw) as layer:
                        diff = "sha256:" + hashlib.file_digest(layer, "sha256").hexdigest()
                    digest = "sha256:" + raw.digest.hexdigest()
                elif member.size <= BODY_LIMIT and start[:1] in {b"{", b"["}:
                    data = file.read()
                    diff = digest = sha(data)
                    documents[name] = json.loads(data)
                else:
                    diff = digest = "sha256:" + hashlib.file_digest(file, "sha256").hexdigest()
            blobs[name] = (digest, diff, member.size)
            if name.startswith("blobs/sha256/"):
                require(name == "blobs/" + digest.replace(":", "/"), "Archive blob digest differs.")
    return blobs, documents


def image_contents(stream, tag, expected_config, *, admission=False):
    blobs, documents = archive_parts(stream)
    ids = {expected_config}
    candidates = []
    docker = documents.get("manifest.json")
    if docker is not None:
        if admission:
            require(len(docker) == 1 and docker[0].get("RepoTags") == [tag],
                    "Archive does not contain only the approved image tag.")
        for item in docker:
            if tag in item.get("RepoTags", []) or len(docker) == 1:
                config = item["Config"]
                if blobs[config][0] == expected_config:
                    candidates.append((config, item["Layers"]))
    index = documents.get("index.json")
    if index:
        if admission:
            require(len(index["manifests"]) == 1 and
                    index["manifests"][0].get("annotations", {}).get("io.containerd.image.name")
                    in {tag, "docker.io/library/" + tag}, "Archive OCI index does not name the approved image.")
        def walk(entries, parents=()):
            require(len(parents) <= 4 and len(entries) <= 32, "Unsupported OCI index.")
            for descriptor in entries:
                digest = descriptor["digest"]
                require(DIGEST.fullmatch(digest), "Invalid OCI digest.")
                path = "blobs/" + digest.replace(":", "/")
                require(blobs[path][0] == digest and blobs[path][2] == descriptor["size"],
                        "OCI descriptor differs from its bytes.")
                document = documents[path]
                if "manifests" in document:
                    walk(document["manifests"], (*parents, digest))
                elif document.get("config", {}).get("digest") == expected_config:
                    config_desc = document["config"]
                    config = "blobs/" + expected_config.replace(":", "/")
                    require(blobs[config][2] == config_desc["size"], "OCI configuration size differs.")
                    layers = []
                    for layer in document["layers"]:
                        require(DIGEST.fullmatch(layer["digest"]), "Invalid OCI layer digest.")
                        blob = "blobs/" + layer["digest"].replace(":", "/")
                        require(blobs[blob][0] == layer["digest"] and blobs[blob][2] == layer["size"],
                                "OCI layer digest or size differs.")
                        layers.append(blob)
                    candidates.append((config, layers))
                    ids.update((digest, *parents))
        walk(index["manifests"])
        # Some stores expose the digest of the exported top-level index.
        if len(index["manifests"]) == 1 and len(ids) > 1:
            ids.add(blobs["index.json"][0])
    require(candidates, "The approved image configuration digest was not found.")
    configuration = documents[candidates[0][0]]
    layers = configuration["rootfs"]["diff_ids"]
    require(configuration["os"] == "linux" and configuration["architecture"] == "amd64"
            and configuration["rootfs"]["type"] == "layers" and isinstance(layers, list)
            and all([blobs[member][1] for member in listed] == layers for _, listed in candidates),
            "Image platform or filesystem layer contents differ.")
    return configuration, layers, ids


def image_metadata(spec, command, *, load=False):
    pick = spec["image_tag"]
    expected = spec["image_id"]
    require(DIGEST.fullmatch(expected) and
            re.fullmatch(r"[a-f0-9]{64}", spec["archive_sha256"]) and
            pick == "iagt-private-owner-staging:" + spec["release"], "Invalid reviewed image identity.")
    file = Path(spec["archive_path"])
    require(file.is_absolute() and not file.is_symlink(), "Use the reviewed regular archive path.")
    with file.open("rb") as archive:
        opened = os.fstat(archive.fileno())
        require(stat.S_ISREG(opened.st_mode) and opened.st_size <= 2 ** 31, "Invalid image archive file.")
        require(hashlib.file_digest(archive, "sha256").hexdigest() == spec["archive_sha256"],
                "Archive SHA-256 differs from the release.")
        archive.seek(0)
        configuration, layers, allowed = image_contents(archive, pick, expected, admission=True)
        labels = configuration["config"]["Labels"]
        require(all(labels.get(key) == spec[field] for key, field in {
            "org.opencontainers.image.revision": "release", "org.iagt.git-tree": "tree",
            "org.iagt.frontend-build": "frontend_build",
        }.items()), "Image source, tree, or frontend build differs.")
        inspect = subprocess.run([*command, "image", "inspect", "--", pick],
                                 capture_output=True, timeout=20)
        if inspect.returncode != 0:
            require(load, "The verified image is not loaded.")
            before = os.fstat(archive.fileno())
            require((before.st_size, before.st_mtime_ns, before.st_ctime_ns) ==
                    (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns), "Archive changed during verification.")
            archive.seek(0)
            loaded = subprocess.run([*command, "image", "load"], stdin=archive, capture_output=True, timeout=180)
            require(loaded.returncode == 0, "Docker image import failed.")
            inspect = subprocess.run([*command, "image", "inspect", "--", pick],
                                     capture_output=True, timeout=20)
        require(inspect.returncode == 0, "Loaded image inspection failed.")
        item, = json.loads(inspect.stdout)
        require(item["Os"] == "linux" and item["Architecture"] == "amd64" and item["RootFS"]["Layers"] == layers,
                "Loaded image platform or filesystem layers differ.")
        with subprocess.Popen([*command, "image", "save", pick], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as exported:
            try:
                _, actual_layers, exported_ids = image_contents(exported.stdout, pick, expected)
                # Drain tar padding before waiting for Docker.
                while exported.stdout.read(1024 * 1024):
                    pass
                require(exported.wait(timeout=20) == 0, "Loaded image export failed.")
            finally:
                if exported.poll() is None:
                    exported.kill()
        require(actual_layers == layers and item["Id"] in allowed | exported_ids,
                "Loaded configuration or Docker store identity differs.")
    return {"config_digest": expected, "store_id": item["Id"], "accepted_image_ids": sorted(allowed | exported_ids),
            "archive_sha256": spec["archive_sha256"],
            "layer_count": len(layers)}


class EngineConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect("/var/run/docker.sock")


def create_container(name, settings):
    connection = EngineConnection("localhost", timeout=30)
    try:
        connection.request("POST", "/containers/create?name=" + name, json.dumps(settings),
                           {"Content-Type": "application/json"})
        response = connection.getresponse()
        data = response.read(BODY_LIMIT)
        require(response.status == 201, f"Direct candidate creation failed (Docker HTTP {response.status}).")
        return json.loads(data)["Id"]
    finally:
        connection.close()


def network_identity(core, name, observed):
    if observed:
        return observed
    resolved = json.loads(core.run([*core.DOCKER, "network", "inspect", "--", name], "Retained network identity"))
    require(len(resolved) == 1 and resolved[0]["Name"] == name and re.fullmatch(r"[a-f0-9]{64}", resolved[0]["Id"]),
            "The stopped container network cannot be resolved uniquely.")
    return resolved[0]["Id"]


def direct_projection(item, core=None):
    networks = {}
    for name, endpoint in sorted(item["NetworkSettings"]["Networks"].items()):
        require(not any((endpoint.get("IPAMConfig") or {}).values()) and
                not endpoint.get("Links") and not endpoint.get("DriverOpts") and not endpoint.get("GwPriority"),
                "Direct staging requires existing dynamic Docker networks without custom endpoint settings.")
        networks[name] = {"NetworkID": network_identity(core, name, endpoint.get("NetworkID"))}
        if endpoint.get("Aliases"):
            networks[name]["Aliases"] = endpoint["Aliases"]
    config = copy.deepcopy(item["Config"])
    host = copy.deepcopy(item["HostConfig"])
    require(not host.get("AutoRemove") and not host.get("VolumesFrom") and not host.get("ContainerIDFile") and
            (host.get("RestartPolicy") or {}).get("Name") != "always" and
            not config.get("MacAddress") and not any(str(host.get(field, "")).startswith("container:") for field in
                                                     ("NetworkMode", "IpcMode", "PidMode", "UTSMode")),
            "Direct staging requires an explicit retained layout without always-restart or shared container namespaces.")
    require(not any(mount["Type"] == "volume" and mount["Name"] not in {
        entry["Source"] for entry in host.get("Mounts") or [] if entry.get("Type") == "volume"
    } | {bind.split(":", 1)[0] for bind in host.get("Binds") or []} for mount in item["Mounts"]),
        "Declare every named volume explicitly before direct replacement.")
    require(not any(mount["Type"] in {"bind", "volume"} and mount["Destination"] not in {
        entry["Target"] for entry in host.get("Mounts") or []
    } | {bind.split(":")[1] for bind in host.get("Binds") or [] if ":" in bind} for mount in item["Mounts"]),
        "Docker inspection contains a mount that is not in the creation configuration.")
    return config, host, networks


def private_direct_settings(core, plan, item, config, host, networks):
    mounts = {mount["Destination"]: mount for mount in item["Mounts"]}
    env = dict(value.split("=", 1) for value in config.get("Env") or [])
    require(len(env) == len(config.get("Env") or []), "Duplicate container environment names.")
    require(not any(env.get(key) for key in ("OPENAI_API_KEY", "ADMIN_PASSWORD", "ADMIN_SESSION_SECRET", "DATABASE_URL")),
            "Move plaintext credential overrides to the existing protected mounts before direct replacement.")
    require(env.get("TRANSLATION_AUTOSTART") == "false" and not host.get("Privileged") and
            not host.get("PublishAllPorts") and not host.get("PortBindings") and
            host.get("NetworkMode") not in {"host", "bridge", "default"} and
            not any(name in {"host", "bridge"} for name in networks),
            "Incumbent lacks the required private bindings or disabled translation autostart.")
    service = {"pid": host["PidMode"], "read_only": host["ReadonlyRootfs"], "user": config["User"],
               "cap_drop": host.get("CapDrop"), "cap_add": host.get("CapAdd"), "security_opt": host.get("SecurityOpt"),
               "command": config["Cmd"], "volumes": [
                   {"type": m["Type"], "target": m["Destination"], "source": m["Source"], "read_only": not m["RW"]}
                   for m in item["Mounts"]]}
    def secret(path):
        mount = mounts.get(path if path.startswith("/") else "/run/secrets/" + path)
        return mount["Source"] if mount and mount["Type"] == "bind" and mount["RW"] is False else None
    core.check_owner_settings(plan, service, env, secret)
    require(not env.get("OPENAI_BASE_URL") and config["Entrypoint"] ==
            ["/bin/sh", "-ec", core.DATABASE_ENTRYPOINT, "iagt-start"], "Direct owner startup wrapper differs.")
    target = secret("iagt_database_url")
    require(target == plan["database_url_file"], "Direct database URL mount differs from the approved plan.")
    info = Path(target).lstat()
    require(stat.S_ISREG(info.st_mode) and not info.st_mode & 0o007, "Direct database URL file is not protected.")
    core.pg_dsn(Path(target).read_text().strip(), plan["postgres"], env.get("DB_SCHEMA"))
    database = core.inspect_container(plan["postgres"]["container_id"])
    pg = plan["postgres"]
    candidates = [endpoint for name, endpoint in database["NetworkSettings"]["Networks"].items()
                  if name in networks and networks[name]["NetworkID"] == endpoint["NetworkID"]
                  and pg["hostname"] in (endpoint.get("Aliases") or []) + (endpoint.get("DNSNames") or [])]
    require(len(candidates) == 1, "The approved database must be on one retained private network.")
    return secret(KEY_TARGET)


def check_translation_network(core, networks):
    name = "iagt-egress"
    require(name in networks, "Missing dedicated translation network. Stop before replacing the incumbent.")
    info = json.loads(core.run([*core.DOCKER, "network", "inspect", "--", name], "Translation egress"))
    require(len(info) == 1 and info[0]["Id"] == networks[name]["NetworkID"]
            and info[0]["Driver"] == "bridge" and info[0]["Internal"] is False,
            "Translation egress must be the pinned non-internal bridge.")


def direct_candidate(core, plan, store_id, *, for_rollback=False):
    direct = plan["direct"]
    name = direct["candidate"]
    require(re.fullmatch(r"iagt-[a-z0-9][a-z0-9-]{1,54}", name), "Pin a private staging candidate name.")
    incumbent = core.inspect_container(direct["incumbent"])
    require(incumbent["Image"] == direct["incumbent_image"] and incumbent["Name"] != "/" + name and
            not (incumbent["Config"].get("Labels") or {}).get("com.docker.compose.project"),
            "Incumbent is not the pinned direct rollback container.")
    config, host, networks = direct_projection(incumbent, core)
    digest = stable_hash((config, host, networks))
    if digest != direct["configuration_sha256"]:
        core.emit({"observed_direct_configuration_sha256": digest})
        raise Refused("Direct container configuration differs. Review the protected configuration before pinning it.")
    if not for_rollback:
        original_key = private_direct_settings(core, plan, incumbent, config, host, networks)
        desired = direct.get("credential_file")
        require(original_key in {None, desired}, "The approved credential path differs from the incumbent mount.")
        if desired or original_key:
            check_translation_network(core, networks)
        if desired:
            protected_credential(desired)
        if desired and not original_key:
            require(KEY_TARGET not in {mount["Destination"] for mount in incumbent["Mounts"]},
                    "Cannot replace an existing incompatible credential mount.")
    identifiers = core.run([*core.DOCKER, "ps", "-aq", "--no-trunc", "--filter", f"name=^/{name}$"],
                           "Direct candidate inventory").splitlines()
    require(len(identifiers) <= 1, "Direct candidate name is ambiguous.")
    existing = core.inspect_container(identifiers[0]) if identifiers else None
    labels = dict(config.get("Labels") or {})
    labels["org.iagt.operator-replacement"] = stable_hash((plan["machine_sha256"], direct, plan["image_id"],
                                                           plan["origin"], plan["release"], plan["tree"]))
    labels["org.iagt.operator-config"] = plan["image_id"]
    config["Labels"] = labels
    config["Env"] = [
        value if not value.startswith("RENDER_GIT_COMMIT=") else "RENDER_GIT_COMMIT=" + plan["release"]
        for value in config["Env"]]
    require(any(value == "RENDER_GIT_COMMIT=" + plan["release"] for value in config["Env"]),
            "The direct incumbent lacks an explicit release health marker.")
    if for_rollback:
        return incumbent, existing, labels
    if desired and not original_key:
        host["Mounts"] = [*(host.get("Mounts") or []),
                          {"Type": "bind", "Source": desired, "Target": KEY_TARGET, "ReadOnly": True,
                           "BindOptions": {"CreateMountpoint": False}}]
    config["Image"] = store_id
    return incumbent, existing, (config, host, networks)


def protected_credential(path):
    secret = Path(path)
    require(secret.is_absolute() and secret.parent.resolve(strict=True) == secret.parent,
            "Use the existing protected provider credential directory.")
    info = secret.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_gid == 10000
            and stat.S_IMODE(info.st_mode) == 0o640 and info.st_nlink == 1 and 1 <= info.st_size <= 4096,
            "Provider credential file is missing protection or outside the supported size.")


def direct_mount_ready(item, path):
    if not path:
        return
    matches = [mount for mount in item["Mounts"] if mount["Destination"] == KEY_TARGET]
    require(len(matches) == 1 and matches[0]["Source"] == path and matches[0]["Type"] == "bind" and
            matches[0]["RW"] is False, "Candidate credential mount does not match the protected read-only path.")


def stop_container(core, item):
    if core.inspect_container(item["Id"])["State"]["Running"]:
        core.run([*core.DOCKER, "stop", "--timeout", "15", item["Id"]], "Stop reviewed container", timeout=30)


def start_container(core, item):
    if not core.inspect_container(item["Id"])["State"]["Running"]:
        core.run([*core.DOCKER, "start", item["Id"]], "Start reviewed container", timeout=30)
    for _ in range(30):
        require(core.inspect_container(item["Id"])["State"]["Running"], "Reviewed container exited during startup.")
        ready = subprocess.run([*core.DOCKER, "exec", item["Id"], "python", "-c",
            "import socket; s=socket.socket(socket.AF_UNIX); s.settimeout(1); s.connect('/run/iagt-owner/app.sock')"],
            capture_output=True, timeout=4)
        if ready.returncode == 0:
            return
        time.sleep(1)
    raise Refused("Reviewed container did not accept a private socket connection.")


def rollback_direct(core, incumbent, candidate, labels):
    if candidate:
        require((candidate["Config"].get("Labels") or {}) == labels,
                "Candidate belongs to a different plan. No containers were stopped.")
        stop_container(core, candidate)
    start_container(core, incumbent)
    core.emit({"phase": "rolled-back", "incumbent_id": incumbent["Id"],
               "retained_candidate_id": candidate["Id"] if candidate else None})


def direct_release(core, plan, action, store_id=None):
    import fcntl
    if action in {"Check", "Verify"}:
        change_direct(core, plan, action, store_id)
        return
    directory = core.OWNER_DIRECTORY
    # Deployment authority already has access to this protected directory. Serialize use of the same owner socket.
    with os.fdopen(os.open(directory / ".operator.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600), "r+b") as lock:
        require(stat.S_ISREG(os.fstat(lock.fileno()).st_mode), "Invalid direct operator lock.")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        change_direct(core, plan, action, store_id)


def change_direct(core, plan, action, store_id):
    rollback = action in {"Rollback", "RollbackFailed"}
    incumbent, candidate, settings = direct_candidate(core, plan, store_id, for_rollback=rollback)
    if rollback:
        rollback_direct(core, incumbent, candidate, settings)
        return
    config, host, networks = settings
    identities = set(plan.get("_store_ids", [store_id]))
    def matches(item):
        current_config, current_host, current_networks = direct_projection(item, core)
        if current_config.get("Image") in identities:
            current_config["Image"] = config.get("Image")
        # Docker can materialize an explicit false for an unset OOM setting.
        # Compare these two forms only here; the incumbent's approval digest stays exact.
        for projection in (host, current_host):
            if "OomKillDisable" in projection:
                value = projection["OomKillDisable"]
                if value is not None and type(value) is not bool:
                    return False
        expected_host = host
        if "OomKillDisable" in host and "OomKillDisable" in current_host:
            expected_host = {**host, "OomKillDisable": host["OomKillDisable"] is True}
            current_host["OomKillDisable"] = current_host["OomKillDisable"] is True
        return item["Image"] in identities and (current_config, current_host, current_networks) == (
            config, expected_host, networks)
    if candidate:
        require(matches(candidate), "Existing candidate differs; leave it stopped for review.")
        require(not (candidate["State"]["Running"] and incumbent["State"]["Running"]),
                "Two containers are already running. Stop for operator review.")
        direct_mount_ready(candidate, plan["direct"].get("credential_file"))
    core.emit({"phase": ("candidate-running" if candidate["State"]["Running"] else "candidate-stopped")
               if candidate else ("incumbent-running" if incumbent["State"]["Running"] else "incumbent-stopped"),
               "incumbent_id": incumbent["Id"], "candidate_id": candidate["Id"] if candidate else None})
    if action == "Check":
        return
    if action == "Verify":
        require(candidate and candidate["State"]["Running"] and not incumbent["State"]["Running"],
                "Expected direct candidate is not the only running container.")
        return
    require(action == "Deploy", "Invalid direct replacement action.")
    try:
        for identifier in core.run([*core.DOCKER, "ps", "-q", "--no-trunc"], "Private socket inventory").splitlines():
            if identifier not in {incumbent["Id"], candidate["Id"] if candidate else None}:
                other = core.inspect_container(identifier)
                require(not any(mount["Source"] == str(core.OWNER_DIRECTORY) for mount in other["Mounts"]),
                        "Another running container owns the private socket mount.")
        if candidate is None:
            require(incumbent["State"]["Running"], "No recorded candidate or running incumbent. Inspect the interrupted operation.")
            identifier = create_container(plan["direct"]["candidate"], {
                **config, "HostConfig": host, "NetworkingConfig": {"EndpointsConfig": {
                    name: {"Aliases": endpoint.get("Aliases")} for name, endpoint in networks.items()
                }}
            })
            candidate = core.inspect_container(identifier)
            require(matches(candidate),
                    "Docker changed the requested candidate settings. The incumbent was kept running.")
            direct_mount_ready(candidate, plan["direct"].get("credential_file"))
        stop_container(core, incumbent)
        start_container(core, candidate)
        if plan["direct"].get("credential_file"):
            core.run([*core.DOCKER, "exec", candidate["Id"], "python", "-c",
                      "import sys; from app.main import owner_openai_key; sys.exit(0 if owner_openai_key() else 2)"],
                     "Provider credential readability in the reviewed container")
    except (Refused, core.Stop, OSError, subprocess.TimeoutExpired):
        # If creation or validation failed first, the original container is still active.
        if not core.inspect_container(incumbent["Id"])["State"]["Running"]:
            rollback_direct(core, incumbent, candidate, config["Labels"])
        raise
    core.emit({"phase": "candidate-running", "incumbent_id": incumbent["Id"], "candidate_id": candidate["Id"]})


if __name__ == "__main__":
    try:
        if sys.argv[1] == "--build-proof":
            _, _, archive, tag, source, tree, build = sys.argv
            with Path(archive).open("rb") as stream:
                archive_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
                stream.seek(0)
                blobs, metadata = archive_parts(stream)
            entry, = metadata["manifest.json"]
            print(json.dumps(image_metadata({
                "archive_path": archive, "archive_sha256": archive_sha256, "image_tag": tag,
                "image_id": blobs[entry["Config"]][0], "release": source, "tree": tree, "frontend_build": build,
            }, ["docker"])))
        else:
            spec = json.loads(sys.argv[1])
            print(json.dumps(image_metadata(spec, ["docker", "--context", "desktop-linux"], load=True)))
    except (Refused, OSError, ValueError, KeyError, TypeError, tarfile.TarError, subprocess.TimeoutExpired) as error:
        print(str(error) if isinstance(error, Refused) else f"Image verification stopped ({type(error).__name__}).",
              file=sys.stderr)
        sys.exit(2)
