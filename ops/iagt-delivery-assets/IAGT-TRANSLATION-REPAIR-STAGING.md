# Translation repair staging update

Use the current isolated Ubuntu staging project and its existing private `:8444` Tailscale Serve route. The application image is built from [PR #17](https://github.com/luciano20081972-ctrl/IAmGodTranslator/pull/17) at `a57bba44d9e3fcf6587864079b1ec68be0d7912e`, tree `1f2ff57a791b06ada14dcc7c20f0cc14461c88d0`, frontend build `9eca026b73e9628a7ad8c804c8f9025431a09b3aa412c0749a757c8887e75d04`. Prior rollback candidate is PR #16 `a01fabac9b1917953454674cbf0cdd5d24f064d8`. Retain the actual previous image and both prior Compose values.

## 1. Read-only preflight

Confirm the selected staging service, project, restored PostgreSQL schema and private Serve URL from the existing deployment. Preserve a qualified staging recovery point and establish that it can be restored. Check recent queue records before retrying the reported launch. A prior request may already have inserted a job. Compare job ID, status, intended item count, actual item count and distinct chapters. Pause the cutover decision if any overlapping job, partial item set, unexpected image, or data discrepancy needs investigation.

From the staging checkout, use the same Compose project, files and environment-file arguments as the running service. Fill these variables from the approved staging record. Set `service=app` when that is the owner-mode service, or `warm` if that is the owner-mode service.

```bash
compose=(docker compose) # Append existing project, file and environment arguments.
service=warm             # Set to the single existing owner-mode service.
staging_schema=...       # Exact restored staging schema, verified before proceeding.
"${compose[@]}" ps "$service"
"${compose[@]}" exec -T "$service" python - --expect-schema "$staging_schema" --novel i-am-god \
  < Inspect-IagtTranslationQueue.py > iagt-staging-before.json
```

The read-only inspector opens one PostgreSQL snapshot using the already-mounted DSN. It emits queue metadata and SHA-256 fingerprints of chapter and edition rows, with no text, settings or credentials in its output. Keep the report private. The `settings_json_present` field checks the known failure mode. For the full translation-column check, run `python tools/prepare_translation_queue.py` from the pinned PR #17 website checkout with its approved protected `DATABASE_URL` and exact `DB_SCHEMA` already supplied. A return of 2 reports missing compatibility columns. The app container skips this repair on startup.

If columns are missing, reproduce and rehearse the additive repair on a fresh disposable restore. Separately approve the exact staged database, schema, columns and recovery point before running the same PR #17 tool with `--apply`. Rerun the read-only schema check and compare the chapter and edition fingerprints. If the staging error differs, retain the redacted traceback and stop the affected repair path. No repair is required where the queue schema already passes.

## 2. Replace the single staging application service

Verify the archive on the Ubuntu host and check the loaded image labels. Keep PostgreSQL, the existing data and secret mounts, the Serve route and `TRANSLATION_AUTOSTART=false` as configured.

```bash
printf '%s  %s\n' '4cd9260120939af34fab319bb3f02f645c62c12e25f025c45f66a7619941a8f7' \
  'IAGT-TRANSLATION-REPAIR-a57bba4-linux-amd64.tar.gz' | sha256sum -c -
docker load --input IAGT-TRANSLATION-REPAIR-a57bba4-linux-amd64.tar.gz
docker image inspect iagt-release:translation-repair-a57bba4 \
  --format '{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}} {{index .Config.Labels "org.iagt.git-tree"}}'
```

Expected image ID is `sha256:301fe8900d48a993e4fd7f8496f4f79b46e88ea8ff17e5913ded9a2b62387c1b`. Match both source labels above. In the existing staging configuration update only these two inputs.

```dotenv
IAGT_OWNER_IMAGE=iagt-release:translation-repair-a57bba4
IAGT_OWNER_RELEASE=a57bba44d9e3fcf6587864079b1ec68be0d7912e
```

```bash
"${compose[@]}" config --format json "$service" | python3 -c \
'import json, sys; print(json.load(sys.stdin)["services"][sys.argv[1]]["image"])' "$service"
"${compose[@]}" up -d --no-deps --force-recreate --pull never --no-build "$service"
"${compose[@]}" exec -T "$service" python - --expect-schema "$staging_schema" --novel i-am-god \
  < Inspect-IagtTranslationQueue.py > iagt-staging-after.json
```

Continue only if the resolved configuration shows the reviewed image for the intended staging service. From the approved tailnet device open the current `:8444/api/desktop/health`. Confirm `ok`, reachable DB, exact commit and frontend build. Compare chapter and edition hashes before and after the app-only restart. In **Retranslate**, enter the exact range and allow retranslation of existing English. Run Estimate and confirm 500 selected and 500 eligible when each has a readable Original and fits the prompt limits. Review the revised budget. Use synthetic content or a disposable restored copy for queue, retry, budget and mocked edit verification. The qualification artifacts already prove those behaviors without paid requests. Actual paid execution requires its own approval.

## 3. Rollback

If health, source identity, edition fingerprints or account access disagree, stop. Restore the two retained prior settings and recreate only the same service with the prior image and the same one-service Compose command. Retest the exact prior private health and fingerprints. Keep data and Serve in place. Ordinarily leave any approved additive queue columns in place because the older app accepts them. A database restore, if separately necessary, uses the rehearsed staging backup and a separate decision about intervening changes.

## Homelab Ops handoff

Pass the exact image ID, archive digest, staging-only Compose inputs, protected recovery receipt, read-only preflight result, private health and rollback identity into the existing Homelab Ops deployment gate when that delivery workflow is approved and available. Keep evidence on the operator host. The Homelab Ops local deployment checks are still a separate [draft workflow](https://github.com/luciano20081972-ctrl/homelab-ops/pull/12).

## Future transition to a single production website

The current acceptance target is the existing private staging route on port 8444. The repository defines `app` and `warm` as possible Compose service names. Identify the actual canonical and legacy instances on the authorized host before changing routes. Use read-only inventory and exact release health checks to classify each entry as candidate, current serving instance, retained rollback, or unrelated.

```bash
"${compose[@]}" ps --all
# For each reviewed IAGT project, substitute its exact project name.
docker ps -a --filter 'label=com.docker.compose.project=REVIEWED_IAGT_PROJECT' \
  --format '{{.ID}} {{.Names}} {{.Image}} {{.Status}} {{.Ports}}'
sudo tailscale serve status --json
```

Keep container IDs, prior image IDs, service labels, ports, private Serve handlers, and the HTTP health results with the protected rollout receipt. The current live container and route inventory is still unverified. Preserve the old containers, images, and routes through the staging rehearsal and production acceptance. Under separate production approval, switch only the chosen canonical route, check the exact image and health end to end from the approved devices, and retain the prior route and app settings for rollback. Retiring any historical instance is a later, separately approved action.

The loaded image ID above is the immutable OCI config digest. The OCI manifest digest in the delivered Docker archive is `sha256:de1190f5395c7b4cba393f87170f7d9a23889bdd7853b5254d997638c30f5d57`. Continuous delivery can use the checked offline archive and verify both values. When the image is promoted to an approved registry, record and validate that registry's immutable digest separately.
