#!/usr/bin/env bash
# Build on a disposable amd64 Linux Docker host. Output stays local unless the workflow authorizes private upload.
set -euo pipefail
: "${1:?reviewed SHA}" "${2:?new output directory}"
sha=$1
out=$(realpath -m "$2")
[[ "$sha" =~ ^[0-9a-f]{40}$ ]]
test "$(git rev-parse HEAD)" = "$sha"
case "$out/" in "$(git rev-parse --show-toplevel)/"*) echo "Use an output path outside the source checkout." >&2; exit 2;; esac
mkdir -- "$out"
work=$(mktemp -d)
pg="iagt-release-pg-${work##*.}"
trap 'docker rm -f "$pg" >/dev/null 2>&1 || true; docker volume rm "$pg" >/dev/null 2>&1 || true; rm -rf -- "$work"' EXIT
git archive "$sha" .github/qualification/python-linux-x86_64-cp312.lock IAmGodTranslator_Render_Deploy ops/iagt-local-deploy | tar -x -C "$work"
website="$work/IAmGodTranslator_Render_Deploy"
ops="$work/ops/iagt-local-deploy"
tree=$(git rev-parse 'HEAD^{tree}')
build=$(cat "$website/config/frontend_build_id")
[[ "$build" =~ ^[0-9a-f]{64}$ ]]
python "$website/tools/frontend_build.py"
mkdir -p "$work/context/wheels" "$out/images"
# Same PR #16 runtime wheel subset, generated from the current A2 hash lock.
awk '!/^(beautifulsoup4|customtkinter|darkdetect|greenlet|playwright|pyyaml|soupsieve)==/' \
  "$work/.github/qualification/python-linux-x86_64-cp312.lock" > "$work/context/runtime.lock"
python -m pip --isolated --disable-pip-version-check download --require-hashes --only-binary :all: \
  --index-url https://pypi.org/simple --dest "$work/context/wheels" -r "$work/context/runtime.lock"
tag="iagt-private-owner-staging:$sha"
docker buildx build --platform linux/amd64 --load --tag "$tag" \
  --build-arg "SOURCE_SHA=$sha" --build-arg "SOURCE_TREE=$tree" --build-arg "FRONTEND_BUILD=$build" \
  --build-context "website=$website" --file "$ops/private-owner.Dockerfile" "$work/context"
archive="$out/images/private-owner-linux-amd64.tar.gz"
docker image save "$tag" | gzip -n > "$archive"
docker image rm "$tag" >/dev/null
docker image load --input "$archive"
proof=$(python "$ops/owner-operator.py" --build-proof "$archive" "$tag" "$sha" "$tree" "$build")
image=$(python -c 'import json,sys; print(json.load(sys.stdin)["config_digest"])' <<< "$proof")
store_id=$(python -c 'import json,sys; print(json.load(sys.stdin)["store_id"])' <<< "$proof")
test "$(docker image inspect --format '{{.Config.User}}' "$tag")" = "10000:10000"

# Both containers have only loopback. The mount carries a disposable PostgreSQL Unix socket.
chmod a+r "$ops/tests/rehearse_image.py"
docker volume create "$pg" >/dev/null
docker run -d --name "$pg" --network none --tmpfs /var/lib/postgresql \
  --mount "type=volume,src=$pg,dst=/var/run/postgresql" \
  -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_DB=iagt_auth_fixture \
  postgres@sha256:882236b897e39051d2368c5ccc6cda944904723506b2dfc97f2a8f5bc9afa382 >/dev/null
timeout 110 docker run --rm --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --tmpfs /tmp:rw,nosuid,nodev,noexec,mode=1777,size=48m \
  --mount "type=volume,src=$pg,dst=/run/fixture-postgres,readonly" \
  --mount "type=bind,src=$ops/tests/rehearse_image.py,dst=/rehearse_image.py,readonly" \
  -e "RENDER_GIT_COMMIT=$sha" "$store_id" python /rehearse_image.py "$sha" "$build"

# Assemble the existing private-owner launcher bundle, without build caches, secret files, or fixture state.
for file in Invoke-IagtPrivateOwner.ps1 OPERATOR-RECEIPTS.md go-live.py owner-operator.py owner-credential.py compose.private-owner.yaml compose.translation-egress.yaml private-owner.plan.example.json; do
  cp "$ops/$file" "$out/$file"
done
cp "$ops/PRIVATE-OWNER-START-HERE.md" "$out/START-HERE.md"
cp "$ops/VERIFIED-RELEASE.md" "$out/VERIFIED-RELEASE.md"
python "$ops/write-private-owner-release.py" "$out" "$sha" "$tree" "$build" "$image" "$tag"
