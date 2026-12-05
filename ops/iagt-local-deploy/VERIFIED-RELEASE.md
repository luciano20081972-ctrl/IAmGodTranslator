# Verified private-owner staging release

This bundle uses the existing IAGT private-owner image, Compose overlay, Homelab backup contract, and operator launcher. Protected preview publication is a separate workflow. Keep this bundle in the private operator directory.

## Confirm and prepare on Windows

Use PowerShell 7.2+, the reviewed Git checkout, and the existing trusted OpenSSH alias. Confirm the [private-owner Actions workflow](https://github.com/luciano20081972-ctrl/IAmGodTranslator/actions/workflows/iagt-private-owner.yml) passed for the exact reviewed head, including A2, Companion/Windows and the image rehearsal. For a current public-repository review, get the ZIP and its SHA-256 from the private delivery handoff. The workspace-built image has its own image ID and archive hash. The hosted job separately qualifies the same source. If a private repository is explicitly enabled for artifact transport, download the bundle from that private run with authenticated `gh run download`. Obtain the SHA-256 of `SHA256SUMS` from the independent receipt or the matching hosted build log, and the expected source identities from the reviewed commit. Keep those inputs separate from the downloaded bundle.

```powershell
# Set these from the verified review and receipt before running the commands.
$Reviewed = '<40-character commit>'
$Run = '<private-owner qualification run ID>'
$Attempt = '<qualification run attempt number>'
$ExpectedManifest = '<independently obtained SHA256SUMS digest>'
$Tree = git rev-parse "${Reviewed}^{tree}"
$Build = git show "${Reviewed}:IAmGodTranslator_Render_Deploy/config/frontend_build_id"
if ((git rev-parse HEAD) -cne $Reviewed) { throw 'Use the reviewed checkout.' }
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

On the staging host, compare `sha256sum -- <archive>` with `image_archive_sha256` in the verified release. After authorization to import into the staging daemon, use `docker image load --input <archive>` and inspect the loaded `image_tag`. Confirm the `Id`, `linux/amd64` platform, and OCI labels `org.opencontainers.image.revision`, `org.iagt.git-tree` and `org.iagt.frontend-build` against the release. Importing the image leaves all containers and data in place.

Before replacing any container, run the [existing read-only queue and sequence checks](START-HERE.md#separately-approved-one-chapter-translation-acceptance) against the incumbent staging service and its protected DB mount. Stop on any nonzero result. Re-resolve the staging Compose config for the new image, retain rollback, and complete the existing exact-plan and receipt review. Only a separately approved staging replacement uses the existing launcher. Its `Verify` action checks the private HTTPS response, source, frontend, DB reachability, owner session, and unelevated denial. A failed identity or health check blocks acceptance. Use only the separately approved same-database rollback if needed.

The automated one-chapter acceptance uses a mocked OpenAI client. Actual paid acceptance and credential changes require separate approval.
