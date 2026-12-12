"""Synthetic archive, engine, credential and direct recovery controls."""

import copy
import gzip
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
op = SimpleNamespace(**runpy.run_path(str(ROOT / "owner-operator.py")))
COMMIT = "ab" * 20
TAG = "iagt-private-owner-staging:" + COMMIT
SOURCE = {"release": COMMIT, "tree": "bc" * 20, "frontend_build": "cd" * 32}
KEY = b"synthetic-operator-test-only"


def tar_bytes(members):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as archive:
        for name, payload in members.items():
            member = tarfile.TarInfo(name)
            member.size = len(payload)
            archive.addfile(member, io.BytesIO(payload))
    return data.getvalue()


def fixture():
    layer = tar_bytes({"fixture.txt": b"isolated fixture"})
    layer_data = gzip.compress(layer, mtime=0)
    config = json.dumps({"architecture": "amd64", "os": "linux",
        "config": {"Cmd": ["/unexecuted-fixture"], "Labels": {
            "org.opencontainers.image.revision": SOURCE["release"], "org.iagt.git-tree": SOURCE["tree"],
            "org.iagt.frontend-build": SOURCE["frontend_build"]}},
        "rootfs": {"type": "layers", "diff_ids": [op.sha(layer)]}}).encode()
    blob = lambda data: "blobs/" + op.sha(data).replace(":", "/")
    manifest = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                           "config": {"mediaType": "application/vnd.oci.image.config.v1+json",
                                      "digest": op.sha(config), "size": len(config)},
                           "layers": [{"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                                       "digest": op.sha(layer_data), "size": len(layer_data)}]}).encode()
    members = {
        "oci-layout": b'{"imageLayoutVersion":"1.0.0"}',
        "index.json": json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json", "manifests": [{
            "mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": op.sha(manifest),
            "size": len(manifest), "annotations": {"io.containerd.image.name": "docker.io/library/" + TAG,
                                                   "org.opencontainers.image.ref.name": COMMIT}}]}).encode(),
        "manifest.json": json.dumps([{"Config": blob(config), "Layers": [blob(layer_data)], "RepoTags": [TAG]}]).encode(),
        blob(config): config, blob(layer_data): layer_data, blob(manifest): manifest,
    }
    return members, op.sha(config), op.sha(manifest), op.sha(layer), blob(layer_data)


class ImageTests(unittest.TestCase):
    def test_classic_and_containerd_identity_controls(self):
        members, config, manifest, layer, _ = fixture()
        data, ids = tar_bytes(members), (config, manifest)
        _, layers, detected = op.image_contents(io.BytesIO(data), TAG, config)
        self.assertEqual(layers, [layer])
        self.assertNotEqual(*ids)
        self.assertTrue(set(ids).issubset(detected))

    def test_altered_layer_config_and_source_are_rejected(self):
        members, config, _, _, blob = fixture()
        original = tar_bytes(members)
        with self.assertRaisesRegex(op.Refused, "blob digest"):
            op.image_contents(io.BytesIO(tar_bytes({**members, blob: gzip.compress(b"altered")})), TAG, config)
        config_blob = "blobs/" + config.replace(":", "/")
        with self.assertRaisesRegex(op.Refused, "blob digest"):
            op.image_contents(io.BytesIO(tar_bytes({**members, config_blob: b"{}"})), TAG, config)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "archive.tar"
            path.write_bytes(original)
            spec = {**SOURCE, "image_id": config, "image_tag": TAG, "archive_path": str(path),
                    "archive_sha256": "f" * 64}
            with self.assertRaisesRegex(op.Refused, "Archive SHA-256"):
                op.image_metadata(spec, [])
            with self.assertRaisesRegex(op.Refused, "Image source"):
                op.image_metadata({**spec, "tree": "0" * 40, "archive_sha256": op.sha(original)[7:]}, [])


class DirectTests(unittest.TestCase):
    def setUp(self):
        def item(identifier, running, name):
            return {"Id": identifier, "State": {"Running": running}, "Image": "sha256:" + "e" * 64,
                    "Name": "/" + name, "Config": {"Labels": {"org.iagt.operator-replacement": "synthetic"},
                                                     "Env": ["TRANSLATION_AUTOSTART=false"]},
                    "HostConfig": {"Memory": 134217728, "ReadonlyRootfs": True,
                                   "SecurityOpt": ["no-new-privileges"], "CapDrop": ["ALL"]},
                    "NetworkSettings": {"Networks": {"fixture": {"NetworkID": "private-network"}}},
                    "Mounts": []}
        self.previous = item("a" * 64, True, "iagt-incumbent")
        self.candidate = item("b" * 64, False, "iagt-candidate")
        self.plan = {"direct": {"candidate": "iagt-candidate"}}
        self.created = False
        self.events = []
        self.failure = False
        self.core = SimpleNamespace(Stop=RuntimeError, DOCKER=["docker"], OWNER_DIRECTORY=Path("/run/iagt-owner"),
                                    run=self.run_engine, inspect_container=self.inspect, emit=lambda value: None)

    def inspect(self, identifier):
        return copy.deepcopy(self.previous if identifier == self.previous["Id"] else self.candidate)

    def run_engine(self, command, label, **kwargs):
        if "ps" in command:
            return "\n".join(item["Id"] for item in (self.previous, self.candidate) if item["State"]["Running"])
        raise AssertionError(label)

    def inputs(self, core, plan, store, *, for_rollback=False):
        existing = self.inspect(self.candidate["Id"]) if self.created else None
        return self.inspect(self.previous["Id"]), existing, (
            self.candidate["Config"]["Labels"] if for_rollback else op.direct_projection(self.previous))

    def create(self, name, settings):
        self.events.append("create")
        self.created = True
        self.assertEqual(settings["HostConfig"], self.previous["HostConfig"])
        return self.candidate["Id"]

    def start(self, core, item):
        name = "candidate" if item["Id"] == self.candidate["Id"] else "incumbent"
        if self.failure and name == "candidate":
            raise op.Refused("synthetic startup failure")
        self.events.append("start-" + name)
        (self.candidate if name == "candidate" else self.previous)["State"]["Running"] = True

    def stop(self, core, item):
        name = "candidate" if item["Id"] == self.candidate["Id"] else "incumbent"
        self.events.append("stop-" + name)
        (self.candidate if name == "candidate" else self.previous)["State"]["Running"] = False

    def operations(self):
        return patch.dict(op.change_direct.__globals__, direct_candidate=self.inputs, create_container=self.create,
                          start_container=self.start, stop_container=self.stop)

    def test_docker_materializes_disabled_flag_without_configuration_drift(self):
        self.previous["HostConfig"]["OomKillDisable"] = None
        self.candidate["HostConfig"]["OomKillDisable"] = False
        with self.operations():
            op.change_direct(self.core, self.plan, "Deploy", self.candidate["Image"])
        self.assertEqual(self.events, ["create", "stop-incumbent", "start-candidate"])
        self.assertIsNone(self.previous["HostConfig"]["OomKillDisable"])

    def test_oom_normalization_still_rejects_configuration_drift(self):
        for field, value in (("OomKillDisable", True), ("OomKillDisable", 0),
                             ("Privileged", True), ("Memory", 0)):
            with self.subTest(field=field, value=value):
                self.setUp()
                self.previous["HostConfig"]["OomKillDisable"] = None
                self.candidate["HostConfig"].update({"OomKillDisable": False, field: value})
                with self.operations(), self.assertRaisesRegex(op.Refused, "Docker changed"):
                    op.change_direct(self.core, self.plan, "Deploy", self.candidate["Image"])
                self.assertEqual(self.events, ["create"])
                self.assertTrue(self.previous["State"]["Running"])
                self.assertFalse(self.candidate["State"]["Running"])

    def test_interrupted_create_and_repeated_deploy(self):
        self.created = True
        self.previous["State"]["Running"] = False
        with self.operations():
            op.change_direct(self.core, self.plan, "Deploy", self.candidate["Image"])
            op.change_direct(self.core, self.plan, "Deploy", self.candidate["Image"])
        self.assertNotIn("create", self.events)
        self.assertTrue(self.candidate["State"]["Running"])
        self.assertFalse(self.previous["State"]["Running"])

    def test_failed_start_restores_previous_and_failed_https_uses_retained_container(self):
        self.failure = True
        with self.operations():
            with self.assertRaisesRegex(op.Refused, "startup failure"):
                op.change_direct(self.core, self.plan, "Deploy", self.candidate["Image"])
            self.assertTrue(self.previous["State"]["Running"])
            self.failure = False
            op.change_direct(self.core, self.plan, "Deploy", self.candidate["Image"])
            op.change_direct(self.core, self.plan, "RollbackFailed", None)
        self.assertEqual(self.events.count("create"), 1)
        self.assertTrue(self.previous["State"]["Running"])
        self.assertFalse(self.candidate["State"]["Running"])


def docker_roundtrip():
    command = ["docker", "--host", "unix:///var/run/docker.sock"]
    members, config, manifest, layer, _ = fixture()
    with tempfile.TemporaryDirectory() as temp:
        archive = Path(temp) / "synthetic.tar"
        data = tar_bytes(members)
        archive.write_bytes(data)
        spec = {**SOURCE, "image_id": config, "image_tag": TAG, "archive_path": str(archive),
                "archive_sha256": op.sha(data)[7:]}
        try:
            proof = op.image_metadata(spec, command, load=True)
            assert proof["layer_count"] == 1 and proof["config_digest"] == config
            print("PASS actual Docker archive import and readback", proof["store_id"], "OCI manifest", manifest)
            repeat = op.image_metadata(spec, command, load=True)
            assert repeat == proof
            real_run = subprocess.run
            def inspect_with_id(*args, **kwargs):
                result = real_run(*args, **kwargs)
                if "inspect" in args[0] and result.returncode == 0:
                    info = json.loads(result.stdout)
                    info[0]["Id"] = manifest
                    result.stdout = json.dumps(info).encode()
                return result
            with patch.object(subprocess, "run", side_effect=inspect_with_id):
                assert op.image_metadata(spec, command)["store_id"] == manifest
            docker_direct(command, proof["store_id"], temp)
        finally:
            subprocess.run([*command, "image", "rm", TAG], capture_output=True, timeout=30)


def docker_direct(command, image, temporary):
    core = SimpleNamespace(**runpy.run_path(str(ROOT / "go-live.py")))
    prefix = "iagt-operator-fixture-" + uuid4().hex[:10]
    network, incumbent, candidate = (prefix + "-" + part for part in ("net", "old", "new"))
    fixture_file = Path(temporary) / "fixture-file"
    fixture_file.write_text("synthetic", encoding="utf-8")
    try:
        core.run([*command, "network", "create", "--internal", network], "Synthetic private network")
        identifier = core.run([*command, "create", "--name", incumbent, "--network", network,
                               "--network-alias", "fixture-app", "--memory", "128m", "--read-only",
                               "--pid", "host", "--restart", "unless-stopped", "--cap-drop", "ALL",
                               "--security-opt", "no-new-privileges", "--env", "TRANSLATION_AUTOSTART=false",
                               "--mount", f"type=bind,src={fixture_file},dst=/fixture,readonly", image],
                              "Synthetic direct incumbent")
        before = core.inspect_container(identifier)
        config, host, networks = op.direct_projection(before, core)
        new_id = op.create_container(candidate, {**config, "HostConfig": host, "NetworkingConfig": {"EndpointsConfig": {
            name: {"Aliases": endpoint.get("Aliases")} for name, endpoint in networks.items()}}})
        after = core.inspect_container(new_id)
        assert op.direct_projection(after, core) == (config, host, networks)
        assert before["Image"] == after["Image"] == image
        assert before["Mounts"] == after["Mounts"] and not after["State"]["Running"]
        print("PASS actual Docker API preserves stopped candidate settings, private network, mount and resource limit")
    finally:
        subprocess.run([*command, "container", "rm", incumbent, candidate], capture_output=True, timeout=30)
        subprocess.run([*command, "network", "rm", network], capture_output=True, timeout=30)


def root_credentials():
    fs = SimpleNamespace(**runpy.run_path(str(ROOT / "owner-credential.py")))
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "test"
        pending = Path(temp) / ".test.iagt-pending"
        pending.write_bytes(KEY + b"\n")
        os.chown(pending, 0, 10000)
        pending.chmod(0o640)
        assert fs.status(path, pending) == "pending"
        assert fs.create(path, pending, io.BytesIO()) == "ready"
        original = path.stat()
        assert fs.create(path, pending, io.BytesIO(b"unwanted substitute")) == "ready"
        assert not pending.exists() and path.read_bytes() == KEY + b"\n" and path.stat().st_ino == original.st_ino
        second = Path(temp) / "second"
        assert fs.create(second, Path(temp) / ".second.iagt-pending", io.BytesIO(KEY)) == "ready"
        assert second.stat().st_gid == 10000 and second.stat().st_mode & 0o777 == 0o640
        print("PASS actual protected credential completion and retry preserved the original inode")


if __name__ == "__main__":
    if "--docker" in sys.argv:
        docker_roundtrip()
    elif "--credential-root" in sys.argv:
        root_credentials()
    else:
        unittest.main(verbosity=2)
