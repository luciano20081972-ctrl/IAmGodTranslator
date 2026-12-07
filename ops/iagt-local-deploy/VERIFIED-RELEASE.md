# Verified private-owner staging release

This bundle uses the existing IAGT private-owner image, Compose overlay, Homelab backup contract, and operator launcher. Protected preview publication is a separate workflow. Keep this bundle in the private operator directory.

## Confirm and prepare on Windows

Use PowerShell 7.2+, the reviewed Git checkout, and the existing trusted OpenSSH alias. Confirm the [private-owner Actions workflow](https://github.com/luciano20081972-ctrl/IAmGodTranslator/actions/workflows/iagt-private-owner.yml) passed for the exact reviewed head, including A2, Companion/Windows and the image rehearsal. For a current public-repository review, get the ZIP and its SHA-256 from the private delivery handoff. The workspace-built image has its own image ID and archive hash. The hosted job separately qualifies the same source. If a private repository is explicitly enabled for artifact transport, download the bundle from that private run with authenticated `gh run download`. Obtain the SHA-256 of `SHA256SUMS` from the independent receipt or the matching hosted build log, and the expected source identities from the reviewed commit. Keep those inputs separate from the downloaded bundle.

```powershell
# Set these from the verified review and receipt before running the commands.
$Reviewed = '<40-character commit>'
$ReviewedTooling = '<40-character reviewed operator commit>'
$Run = '<private-owner qualification run ID>'
$Attempt = '<qualification run attempt number>'
$ExpectedManifest = '<independently obtained SHA256SUMS digest>'
$Tree = git rev-parse "${Reviewed}^{tree}"
$Build = git show "${Reviewed}:IAmGodTranslator_Render_Deploy/config/frontend_build_id"
if ((git rev-parse HEAD) -cne $ReviewedTooling) { throw 'Use the reviewed operator checkout.' }
$Pins = @{
    BundleDirectory = $Bundle
    ExpectedManifestSha256 = $ExpectedManifest
    ReviewedCommit = $Reviewed
    ReviewedTree = $Tree
    ReviewedFrontendBuild = $Build
    QualificationRun = $Run
    QualificationAttempt = $Attempt
}
$Launcher = '.\ops\iagt-local-deploy\Invoke-IagtPrivateOwner.ps1'
& $Launcher -Action VerifyBundle @Pins
if ($LASTEXITCODE -ne 0) { throw 'Bundle verification failed.' }
& $Launcher -Action PrepareStaging @Pins -Plan $ExistingStagingPlan -OutputPlan $NewStagingPlan
if ($LASTEXITCODE -ne 0) { throw 'Staging plan preparation failed.' }
```

Set `$Bundle` to the verified extraction directory. Before extracting a supplied ZIP, compare `(Get-FileHash -LiteralPath $Zip).Hash` with the independent ZIP digest and extract into a fresh directory. `$ExistingStagingPlan` must belong to the isolated staging site. `$NewStagingPlan` must be a fresh file in the protected operator directory. Inspect the copied site and rollback identities. The draft deliberately leaves the image, restore, rehearsal and resolved Compose receipts pending. Use the same database, schema, private route, owner allowlist, existing protected credential file paths and rollback image. Keep `TRANSLATION_AUTOSTART=false`.

## Secure staging handoff

Use the existing staging SSH alias with its pinned host fingerprint. Confirm the staging host through the launcher’s read-only `Preflight` inventory. Only after staging transfer approval, upload the image archive by SFTP via `scp` to the already approved private staging inbox. Set `$StagingTarget` to that alias and `$StagingInbox` to the existing absolute staging inbox.

```powershell
$Archive = Join-Path $Bundle 'images/private-owner-linux-amd64.tar.gz'
if ($StagingTarget -cnotmatch '^[A-Za-z0-9][A-Za-z0-9_.-]*(?:@[A-Za-z0-9][A-Za-z0-9_.-]*)?$' -or
    $StagingInbox -cnotmatch '^/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+$' -or
    $StagingInbox -match '(^|/)[.]{1,2}(/|$)') { throw 'Use the approved SSH target and staging inbox.' }
$Remote = "${StagingInbox}/iagt-owner-${Reviewed}.tar.gz"
scp -o BatchMode=yes -o StrictHostKeyChecking=yes -o ForwardAgent=no -o ClearAllForwardings=yes `
    -- $Archive "${StagingTarget}:$Remote"
if ($LASTEXITCODE -ne 0) { throw 'Staging transfer failed.' }
```

Keep the existing archive at its approved staging path. Use `PrepareStaging -RemoteArchive $Remote` to bind that path and the release digests to the plan. `VerifyImage` checks the archive and re-exports the loaded image to verify its content. If the tag is absent, the separately approved `ImportImage` action first checks the archive and then imports it into the staging daemon. A repeated import verifies the existing image. An existing mismatched tag stops for review. A Docker store can report the configuration digest, an OCI manifest digest, or the index digest. The launcher verifies the exact configuration bytes, ordered uncompressed layer digests, source markers, and platform before accepting the store identity.

Before replacing any container, run the [existing read-only queue and sequence checks](START-HERE.md#separately-approved-one-chapter-translation-acceptance) against the incumbent staging service and its protected DB mount. Stop on any nonzero result. Re-resolve the staging Compose config for the new image, retain rollback, and complete the existing exact-plan and receipt review. Only a separately approved staging replacement uses the existing launcher. Its `Verify` action checks the private HTTPS response, source, frontend, DB reachability, owner session, and unelevated denial. A failed identity or health check blocks acceptance. Use only the separately approved same-database rollback if needed.

The automated one-chapter acceptance uses a mocked OpenAI client. Actual paid acceptance and credential changes require separate approval.

## Direct-container staging layout

Use the same launcher from the reviewed tooling checkout and the original independently pinned image bundle. Fill the existing site plan with this `direct` section and the already observed owner endpoint, PostgreSQL identity, previous commit/build, rollback compatibility, protected mount paths and receipt fields. The incumbent ID and image ID come from protected, local container inspection. The candidate name is distinct and stays the same across retries.

```json
{
  "direct": {
    "incumbent": "<full existing container ID>",
    "incumbent_image": "sha256:<observed incumbent image ID>",
    "candidate": "iagt-staging-candidate",
    "configuration_sha256": "REVIEW_REQUIRED",
    "credential_file": "/absolute/protected/staging-openai-file"
  }
}
```

Direct actions use the existing authorized Ubuntu administrator connection and noninteractive `sudo`. Keep the same Tailscale Serve Unix route and dynamic private Docker networks. `Preflight` reports the incumbent configuration digest for local review and then stops until it is pinned. It also reports whether the incumbent or a candidate is running or stopped. Layouts with static endpoint settings, container-dependent namespaces, implicit volumes, public bindings or an `always` restart policy require operator review before using this path. Use the observed direct container with `docker exec` in the read-only queue and sequence procedure.

`CredentialStatus` reports whether the protected file is ready, missing, or has a pending write. With approval for the exact plan SHA, use `InstallCredential -ApprovedAction InstallCredential -ApprovedPlanSha256 $PlanHash`. The launcher prompts with masked input only when the file needs data. Repeat the same action to finish a valid pending file or reuse the installed file. If interruption occurred before the complete value reached the protected host file, enter the existing credential again. The SSH invocation carries only nonsecret code and plan data in arguments, and the credential through stdin. The credential directory must already be root-owned and protected. The file is retained at mode 0640 with owner root and group 10000. Direct mode preserves an existing approved read-only bind or adds that one bind at `/run/secrets/iagt_openai_api_key`. Compose mode can set `provider_credential_file` and use the already documented approved read-only overlay.

A separately approved direct `Deploy` includes immediate recovery to the retained container if startup or the end-to-end private HTTPS check fails. A failed or interrupted connection has an unknown phase until read-only preflight is repeated. Use the same plan on retry. The launcher reuses an exact stopped candidate and refuses unrelated containers. Both containers and their mounts are retained after an attempted replacement. A planned later rollback still uses the previously approved rollback process. Keep `TRANSLATION_AUTOSTART=false`. Any paid acceptance remains separate.
