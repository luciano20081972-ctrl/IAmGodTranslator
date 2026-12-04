#!/usr/bin/env bash
# In a disposable GitHub-hosted daemon. Never run this against VM 100's daemon.
set -euo pipefail
: "${1:?lane}" "${2:?commit}"
lane=$1
sha=$2
case "$lane" in iagt|mil) ;; *) exit 2 ;; esac
[[ "$sha" =~ ^[a-f0-9]{40}$ ]]
test "$(git rev-parse HEAD)" = "$sha"
tree=$(git rev-parse HEAD^{tree})
builddir=$(mktemp -d)
fixture="homelab-smoke-$lane-${sha:0:12}"
trap 'docker stop --time 2 "$fixture" >/dev/null 2>&1 || true; rm -rf -- "$builddir"' EXIT
git archive "$sha" | tar -x -C "$builddir"
if [[ -n "${3:-}" ]]; then
  # Homelab hosted R1 fixture only. Published jobs use the tracked adapter.
  mkdir -p "$builddir/.homelab-preview"
  cp -- "$3/$lane.Dockerfile" "$3/preview_app.py" "$builddir/.homelab-preview/"
fi
test -f "$builddir/.homelab-preview/preview_app.py"
tag="homelab-reviewed-preview:$sha"
docker build --platform linux/amd64 --label "org.opencontainers.image.revision=$sha" \
  --label "org.homelab.git-tree=$tree" --tag "$tag" \
  --file "$builddir/.homelab-preview/$lane.Dockerfile" "$builddir"
docker run -d --name "$fixture" --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --memory 640m --cpus 1 --pids-limit 64 \
  --tmpfs /tmp:rw,noexec,nosuid,nodev,mode=1777,size=96m \
  --env PREVIEW_CI_LOOPBACK=1 "$tag"
test "$(docker inspect --format '{{.HostConfig.NetworkMode}} {{.HostConfig.ReadonlyRootfs}}' "$fixture")" = "none true"
if ! timeout 95s docker exec "$fixture" python -c '
import json, os, time, urllib.request
for _ in range(45):
    try:
        with urllib.request.urlopen("http://127.0.0.1:8080/__preview_ready", timeout=1) as response:
            assert json.load(response) == {"ready": True}
        with urllib.request.urlopen("http://127.0.0.1:8080/", timeout=2) as response:
            assert response.status == 200 and b"<html" in response.read(256 * 1024).lower()
        path = "/api/novels" if os.environ["PREVIEW_APP"] == "iagt" else "/api/v1/assets"
        with urllib.request.urlopen("http://127.0.0.1:8080" + path, timeout=3) as response:
            data = json.load(response)
            if os.environ["PREVIEW_APP"] == "iagt":
                assert "homelab-fixture" in json.dumps(data)
            else:
                assert data.get("items"), "synthetic asset data missing"
        break
    except (OSError, ValueError, AssertionError):
        time.sleep(1)
else:
    raise SystemExit("preview-readiness-or-site-failed")
'; then
  docker logs --tail 35 "$fixture" >&2
  exit 2
fi
if [ "$lane" = iagt ]; then
  # Check local credential, DB, translation and egress boundaries without
  # contacting any external endpoint or putting environment values in logs.
  test "$(docker inspect --format '{{len .HostConfig.Binds}} {{len .HostConfig.PortBindings}} {{.HostConfig.Privileged}}' "$fixture")" = "0 0 false"
  docker exec "$fixture" python -c '
import os, socket
from pathlib import Path
assert {name for _, name in socket.if_nameindex()} == {"lo"}, "preview-network-interface"
assert os.environ.get("DATABASE_URL") == "sqlite:////tmp/preview.sqlite", "preview-db"
assert Path("/tmp/preview.sqlite").is_file(), "preview-fixture-db-missing"
assert os.environ.get("TRANSLATION_AUTOSTART") == "false", "preview-autostart"
assert os.environ.get("AUTH_ENABLED") == "false", "preview-auth-mode"
for key in ("OPENAI_API_KEY", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_URL", "ADMIN_PASSWORD", "ADMIN_SESSION_SECRET"):
    assert not os.environ.get(key), "unexpected-preview-credential"
assert not Path("/run/secrets").exists(), "unexpected-secret-mount"
print("Synthetic SQLite, credential absence, disabled translation autostart, and loopback-only network passed.")
'
fi
docker inspect --format '{{.Id}} {{json .Config.Labels}}' "$tag"
docker image save --output preview-image.tar "$tag"
sha256sum preview-image.tar > preview-image.sha256
cat preview-image.sha256
