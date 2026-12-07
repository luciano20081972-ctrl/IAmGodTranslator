#requires -Version 7.2
[CmdletBinding()]
param(
    [ValidateSet('VerifyBundle','PrepareStaging','Preflight','BackupPlan','Backup','LoadImage','VerifyImage','ImportImage',
                 'CredentialStatus','InstallCredential','Deploy','Verify','Rollback')]
    [string] $Action = 'Preflight',
    [string] $SshTarget,
    [string] $Plan,
    [string] $ReceiptDirectory,
    [ValidateSet('Deploy','Rollback','ImportImage','InstallCredential')] [string] $ApprovedAction,
    [ValidatePattern('^[a-f0-9]{64}$')] [string] $ApprovedPlanSha256,
    [string] $BackupCheckout,
    [string] $BackupEnvironment,
    [string] $BackupScopeManifest,
    [ValidatePattern('^[a-f0-9]{64}$')] [string] $ApprovedBackupScopeSha256,
    [string] $BundleDirectory = $PSScriptRoot,
    [ValidatePattern('^[a-f0-9]{64}$')] [string] $ExpectedManifestSha256,
    [ValidatePattern('^[a-f0-9]{40}$')] [string] $ReviewedCommit,
    [ValidatePattern('^[a-f0-9]{40}$')] [string] $ReviewedTree,
    [ValidatePattern('^[a-f0-9]{64}$')] [string] $ReviewedFrontendBuild,
    [ValidatePattern('^[1-9][0-9]*$')] [string] $QualificationRun,
    [ValidatePattern('^[1-9][0-9]*$')] [string] $QualificationAttempt,
    [string] $OutputPlan,
    [string] $RemoteArchive
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath $BundleDirectory).Path

function Hash-File([string] $Path) {
    (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}
$seen = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
$sums = Join-Path $root 'SHA256SUMS'
if ($ExpectedManifestSha256 -and (Hash-File $sums) -cne $ExpectedManifestSha256) {
    throw 'Bundle manifest differs from the independent SHA-256.'
}
foreach ($line in Get-Content -LiteralPath $sums) {
    if ($line -cnotmatch '^([a-f0-9]{64})  ([A-Za-z0-9_./-]+)$') { throw 'Invalid package manifest.' }
    $want, $name = $Matches[1], $Matches[2]
    if ($name.StartsWith('/') -or $name -match '(^|/)[.]{1,2}(/|$)' -or !$seen.Add($name)) {
        throw 'Invalid package member.'
    }
    if ((Hash-File (Join-Path $root $name)) -cne $want) { throw "Package checksum differs for $name." }
}
foreach ($name in @('Invoke-IagtPrivateOwner.ps1','go-live.py','release.json','images/private-owner-linux-amd64.tar.gz')) {
    if (!$seen.Contains($name)) { throw "Missing package member $name." }
}
$release = Get-Content -Raw -LiteralPath (Join-Path $root 'release.json') | ConvertFrom-Json
$qualified = $release.format -ceq 'iagt-private-owner-staging-v1'
if ($qualified -or $ExpectedManifestSha256 -or $Action -eq 'PrepareStaging') {
    if (!$qualified -or !$ExpectedManifestSha256 -or !$ReviewedCommit -or !$ReviewedTree -or !$ReviewedFrontendBuild -or
        !$QualificationRun -or !$QualificationAttempt) {
        throw 'Pin the independently obtained manifest hash, reviewed source and qualification run.'
    }
    if ($release.repository -cne 'luciano20081972-ctrl/IAmGodTranslator' -or
        $release.commit -cne $ReviewedCommit -or $release.tree -cne $ReviewedTree -or
        $release.frontend_build -cne $ReviewedFrontendBuild -or $release.platform -cne 'linux/amd64' -or
        $release.image -cnotmatch '^sha256:[a-f0-9]{64}$' -or
        $release.image_tag -cne "iagt-private-owner-staging:${ReviewedCommit}" -or
        $release.image_archive -cne 'images/private-owner-linux-amd64.tar.gz' -or
        $release.qualification.head_commit -cne $ReviewedCommit -or
        [string]$release.qualification.run_id -cne $QualificationRun -or
        [string]$release.qualification.attempt -cne $QualificationAttempt -or
        $release.qualification.workflow -cne '.github/workflows/iagt-private-owner.yml' -or
        (Hash-File (Join-Path $root $release.image_archive)) -cne $release.image_archive_sha256) {
        throw 'Package identity differs from the reviewed release or qualification run.'
    }
}
if ($Action -eq 'VerifyBundle') { Write-Host 'Private-owner release package checksums verified.'; exit 0 }

if ($Action -eq 'PrepareStaging') {
    if (!$Plan -or !$OutputPlan) { throw 'Supply the existing staging site plan and a new output path.' }
    $site = Get-Content -Raw -LiteralPath $Plan | ConvertFrom-Json -AsHashtable
    if ($site.app -cne 'iagt' -or $site.mode -cne 'owner' -or
        $site.origin -cnotmatch '^https://[a-z0-9][a-z0-9.-]+[.]ts[.]net(?::[1-9][0-9]{0,4})?$' -or
        !$site.postgres.schema -or (!$site.direct -and (@($site.services).Count -ne 1 -or
        $site.services[0] -cnotmatch '^(app|warm)$' -or !$site.deploy.images -or !$site.rollback.images))) {
        throw 'Supply the existing private-owner staging plan with its known PostgreSQL and rollback identities.'
    }
    $site.release = $release.commit
    $site.tree = $release.tree
    $site.image_id = $release.image
    if (!$site.direct) {
        $site.deploy.images[$site.services[0]] = $release.image
        $site.deploy.config_sha256 = 'REVIEW_REQUIRED'
    } elseif (!$RemoteArchive -and !$site.archive_path) {
        throw 'Pin the path of the already transferred staging archive.'
    }
    if ($RemoteArchive) { $site.archive_path = $RemoteArchive }
    if ($site.archive_path) {
        $site.archive_sha256 = $release.image_archive_sha256
        $site.image_tag = $release.image_tag
        $site.frontend_build = $release.frontend_build
    }
    $site.image_receipt = 'REVIEW_REQUIRED'
    $site.staged_test_receipt = 'REVIEW_REQUIRED'
    $site.restore_receipt = 'REVIEW_REQUIRED'
    $path = $PSCmdlet.GetUnresolvedProviderPathFromPSPath($OutputPlan)
    $bytes = [Text.Encoding]::UTF8.GetBytes(($site | ConvertTo-Json -Depth 15) + "`n")
    $stream = [IO.File]::Open($path, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
    try { $stream.Write($bytes, 0, $bytes.Length) } finally { $stream.Dispose() }
    $identity = if ($site.direct) { 'retained container configuration' } else { 'resolved Compose identity' }
    Write-Host "Local staging draft prepared. Recheck the $identity and receipts before approval."
    Write-Host "Draft plan SHA-256 $(Hash-File $path)"
    exit 0
}

if ($Action -in @('BackupPlan','Backup')) {
    if (!$BackupCheckout -or !$BackupEnvironment -or !$BackupScopeManifest) { throw 'Use the existing scoped backup checkout and manifests.' }
    $rev = & git -C $BackupCheckout rev-parse HEAD
    if ($LASTEXITCODE -ne 0 -or $rev -cne $release.homelab_backup_commit) { throw 'Wrong backup checkout.' }
    $changes = & git -C $BackupCheckout status --porcelain
    if ($LASTEXITCODE -ne 0 -or $changes) { throw 'Use a clean backup checkout.' }
    $steps = @('-ReviewedSha',$release.homelab_backup_commit,'-EnvironmentFile',$BackupEnvironment,
               '-ScopeManifest',$BackupScopeManifest)
    if ($Action -eq 'Backup') {
        if (!$ApprovedBackupScopeSha256) { throw 'Exact backup-scope approval required.' }
        $steps += @('-ApprovedScopeSha256',$ApprovedBackupScopeSha256,'-Execute')
    }
    & pwsh -NoProfile -File (Join-Path $BackupCheckout 'scripts/Invoke-HomelabBackup.ps1') @steps
    if ($LASTEXITCODE -ne 0) { throw 'The existing encrypted backup operation stopped.' }
    exit 0
}
if ($Action -eq 'LoadImage') {
    $endpoint = & docker context inspect desktop-linux --format '{{.Endpoints.docker.Host}}'
    if ($LASTEXITCODE -ne 0 -or $endpoint -ne 'npipe:////./pipe/dockerDesktopLinuxEngine') {
        throw 'Import the image into local Windows Docker Desktop only.'
    }
    if ($qualified) {
        $spec = @{
            image_tag = $release.image_tag; image_id = $release.image; release = $release.commit
            archive_sha256 = $release.image_archive_sha256; tree = $release.tree; frontend_build = $release.frontend_build
            archive_path = (Join-Path $root $release.image_archive)
        } | ConvertTo-Json -Compress
        & python (Join-Path $PSScriptRoot 'owner-operator.py') $spec
        if ($LASTEXITCODE -ne 0) { throw 'Image import or content verification failed.' }
        exit 0
    }
    & docker --context desktop-linux load --input (Join-Path $root 'images/private-owner-linux-amd64.tar.gz')
    if ($LASTEXITCODE -ne 0) { throw 'Image import failed.' }
    $id = & docker --context desktop-linux image inspect $release.image --format '{{.Id}}'
    if ($LASTEXITCODE -ne 0 -or $id -cne $release.image) { throw 'Imported image identity differs.' }
    exit 0
}

if (!$SshTarget) { $SshTarget = Read-Host 'Existing trusted Ubuntu SSH alias or user@host' }
if ($SshTarget -cnotmatch '^[A-Za-z0-9][A-Za-z0-9_.-]*(?:@[A-Za-z0-9][A-Za-z0-9_.-]*)?$') {
    throw 'Use the existing trusted SSH target.'
}

$operation = if ($Action -eq 'Preflight') { if ($Plan) { 'Check' } else { 'Inspect' } } else { $Action }
$payload = 'owner'
$origin = $null
$site = $null

function Read-Receipt([string] $Name) {
    $path = Join-Path $ReceiptDirectory "$Name.txt"
    $bytes = [IO.File]::ReadAllBytes($path)
    $actual = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($bytes)).ToLowerInvariant()
    if ($site.$Name -cne $actual) { throw "Approved evidence differs for $Name." }
    [Text.Encoding]::UTF8.GetString($bytes).TrimStart([char]0xFEFF)
}

if ($operation -ne 'Inspect') {
    if (!$Plan) { throw 'Supply the protected owner rollout plan.' }
    $bytes = [IO.File]::ReadAllBytes((Resolve-Path -LiteralPath $Plan).Path)
    if ($bytes.Length -gt 8192) { throw 'Plan exceeds 8192 bytes.' }
    $site = [Text.Encoding]::UTF8.GetString($bytes).TrimStart([char]0xFEFF) | ConvertFrom-Json
    $hash = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($bytes)).ToLowerInvariant()
    if ($site.mode -cne 'owner' -or $site.release -cne $release.commit -or $site.tree -cne $release.tree -or
        $site.image_id -cne $release.image -or $site.ssh_target -cne $SshTarget) { throw 'Site plan identity differs.' }
    $origin = $site.origin
    if ($origin -cnotmatch '^https://[a-z0-9][a-z0-9.-]+[.]ts[.]net(?::[1-9][0-9]{0,4})?$') {
        throw 'Pin one exact existing private HTTPS origin.'
    }
    Write-Host "Plan SHA-256 $hash"
    if ($site.direct -or $site.archive_path -or $Action -in @('VerifyImage','ImportImage','CredentialStatus','InstallCredential')) {
        if (!$qualified) { throw 'Use the independently verified staging bundle and release pins.' }
        if (($site.direct -or $site.archive_path -or $Action -in @('VerifyImage','ImportImage')) -and
            ($site.archive_path -cnotmatch '^/[A-Za-z0-9_./-]+$' -or $site.archive_path -match '(^|/)[.]{1,2}(/|$)' -or
             $site.archive_sha256 -cne $release.image_archive_sha256 -or
             $site.image_tag -cne $release.image_tag -or $site.frontend_build -cne $release.frontend_build)) {
            throw 'Staging archive identity or path differs from the verified release.'
        }
        if ($Action -in @('ImportImage','InstallCredential') -and
            ($ApprovedAction -cne $Action -or $ApprovedPlanSha256 -cne $hash)) {
            throw 'The exact image import or credential action requires separate owner approval.'
        }
    }
    if ($Action -in @('Deploy','Rollback')) {
        if ($ApprovedAction -cne $Action -or $ApprovedPlanSha256 -cne $hash -or !$ReceiptDirectory) {
            throw 'The exact operation and plan require separate owner approval.'
        }
        foreach ($name in @('rollback_receipt','data_authority_receipt','image_receipt','ingress_receipt')) {
            [void](Read-Receipt $name)
        }
        $backup = Read-Receipt 'backup_receipt' | ConvertFrom-Json
        $restore = Read-Receipt 'restore_receipt' | ConvertFrom-Json
        if ($backup.status -cne 'PASS' -or $backup.archive_sha256 -cnotmatch '^[a-f0-9]{64}$' -or
            $backup.machine_sha256 -cne $site.machine_sha256 -or $backup.database -cne $site.postgres.database -or
            $backup.schema -cne $site.postgres.schema -or $restore.status -cne 'PASS' -or
            $restore.archive_sha256 -cne $backup.archive_sha256 -or $restore.release -cne $release.commit) {
            throw 'Backup and protected isolated restore do not match this site and release.'
        }
        $staged = Read-Receipt 'staged_test_receipt' | ConvertFrom-Json
        if ($staged.status -cne 'PASS' -or $staged.image -cne $release.image -or $staged.release -cne $release.commit -or
            $staged.owner_mapping_sha256 -cne $site.allowlist_sha256) { throw 'The site staging receipt does not match the approved image and owner mapping.' }
        if ($Action -eq 'Deploy') {
            $now = [DateTimeOffset]::UtcNow
            if (!$backup.completed_at_utc -or !$site.backup_valid_until_utc -or
                [DateTimeOffset]$backup.completed_at_utc -gt $now -or [DateTimeOffset]$site.backup_valid_until_utc -lt $now) {
                throw 'The reviewed backup is outside the approved window.'
            }
        } elseif ($site.rollback_expected_commit -cnotmatch '^[a-f0-9]{40}$' -or
                  $site.rollback_expected_build -cnotmatch '^[a-f0-9]{64}$') {
            throw 'Pin the prior served commit and build before authorizing rollback.'
        }
    }
    $payload = [Convert]::ToBase64String($bytes)
}
$ssh = (Get-Command ssh -CommandType Application | Select-Object -First 1).Source
$opts = @('-T','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=8',
          '-o','ServerAliveInterval=15','-o','ServerAliveCountMax=3','-o','ForwardAgent=no','-o','ClearAllForwardings=yes')
function New-CredentialRemoteCommand([string] $Script64, [string] $Verb, [string] $Payload, [string] $PlanHash) {
    # OpenSSH joins remote arguments into a shell command. Keep quoting in one literal,
    # and put only base64/alphanumeric nonsecret values in its argument positions.
    $stub = 'import base64,sys;exec(compile(base64.b64decode(sys.argv[1]),"owner-credential","exec"))'
    "sudo -n python3 -I -c '$stub' $Script64 $Verb $Payload $PlanHash"
}

function Invoke-CredentialOperation([string] $Verb, [SecureString] $Secret) {
    $scriptBytes = [IO.File]::ReadAllBytes((Join-Path $PSScriptRoot 'owner-credential.py'))
    $line = New-CredentialRemoteCommand ([Convert]::ToBase64String($scriptBytes)) $Verb $payload $hash
    $settings = [Diagnostics.ProcessStartInfo]::new($ssh)
    $settings.UseShellExecute = $false
    $settings.RedirectStandardInput = $true
    $settings.StandardInputEncoding = [Text.UTF8Encoding]::new($false)
    $settings.RedirectStandardOutput = $true
    $settings.RedirectStandardError = $true
    foreach ($value in ($opts + @($SshTarget, $line))) { $settings.ArgumentList.Add($value) }
    $process = [Diagnostics.Process]::Start($settings)
    $stdout = $process.StandardOutput.ReadToEndAsync()
    $stderr = $process.StandardError.ReadToEndAsync()
    try {
        if ($Secret) {
            if ($Secret.Length -lt 1 -or $Secret.Length -gt 4096) { throw 'Invalid protected credential length.' }
            $clear = [byte[]]::new($Secret.Length)
            $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Secret)
            try {
                for ($index = 0; $index -lt $clear.Length; $index++) {
                    $code = [Runtime.InteropServices.Marshal]::ReadInt16($ptr, 2 * $index)
                    if ($code -lt 33 -or $code -gt 126) { throw 'Use the original printable ASCII credential.' }
                    $clear[$index] = [byte]$code
                }
                $process.StandardInput.BaseStream.Write($clear, 0, $clear.Length)
            } finally {
                [Array]::Clear($clear)
                [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr)
            }
        }
        $process.StandardInput.Close()
        if (!$process.WaitForExit(30000)) { throw 'SSH credential operation did not complete.' }
        $answer = $stdout.GetAwaiter().GetResult().Trim()
        [void]$stderr.GetAwaiter().GetResult()
        if ($process.ExitCode -ne 0 -or $answer -cnotmatch '^(ready|missing|pending|incomplete)$') {
            throw 'SSH credential operation stopped. Check the approved protected path, host key and sudo access.'
        }
        return $answer
    } finally {
        if (!$process.HasExited) { $process.Kill($true) }
        $process.Dispose()
    }
}

if ($Action -in @('CredentialStatus','InstallCredential')) {
    $state = Invoke-CredentialOperation 'status'
    if ($Action -eq 'InstallCredential' -and $state -cne 'ready') {
        $secret = if ($state -ne 'pending') { Read-Host 'OpenAI project credential' -AsSecureString }
        try { $state = Invoke-CredentialOperation 'create' $secret } finally { if ($secret) { $secret.Dispose() } }
    }
    Write-Host "Protected provider credential status $state"
    exit 0
}

function Invoke-OwnerOperation([string] $Verb) {
    $operator = [Convert]::ToBase64String([IO.File]::ReadAllBytes((Join-Path $PSScriptRoot 'owner-operator.py')))
    $prefix = "import base64, sys, types`nimported = types.ModuleType('owner_operator')`nsys.modules[imported.__name__] = imported`nexec(compile(base64.b64decode('$operator'), 'owner-operator', 'exec'), imported.__dict__)`n"
    $source = $prefix + (Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'go-live.py'))
    $program = if ($site.direct) { 'sudo -n python3' } else { 'python3' }
    $source | & $ssh @opts $SshTarget "$program -I - $Verb $payload"
    if ($LASTEXITCODE -ne 0) { throw 'Ubuntu operation stopped. Inspect the sanitized phase and retry only the same approved plan.' }
}

function Test-PrivateHealth([bool] $Prior) {
    $curl = (Get-Command curl.exe -CommandType Application | Select-Object -First 1).Source
    $health = & $curl -q --noproxy '*' -fsS --max-time 15 "$origin/api/desktop/health" 2>$null
    if ($LASTEXITCODE -ne 0) { throw 'Private HTTPS check failed.' }
    try { $health = $health | ConvertFrom-Json } catch { throw 'Private HTTPS health returned invalid JSON.' }
    $commit = if ($Prior) { $site.rollback_expected_commit } else { $release.commit }
    $build = if ($Prior) { $site.rollback_expected_build } else { $release.frontend_build }
    if ($health.ok -isnot [bool] -or !$health.ok -or $health.database -cne 'reachable' -or
        $health.deployment_source_commit -cne $commit -or $health.frontend_build_id -cne $build) {
        throw 'Private route returned an unexpected image, frontend or database state.'
    }
    if (!$Prior -or $site.direct) {
        $account = & $curl -q --noproxy '*' -fsS --max-time 15 "$origin/api/account/me" 2>$null
        if ($LASTEXITCODE -ne 0) { throw 'Tailnet owner session was not confirmed.' }
        try { $account = $account | ConvertFrom-Json } catch { throw 'Private owner check returned invalid JSON.' }
        if ($account.authenticated -isnot [bool] -or !$account.authenticated) { throw 'Tailnet owner session was not confirmed.' }
        $denied = & $curl -q --noproxy '*' -sS -o NUL -w '%{http_code}' --max-time 15 "$origin/api/admin/users" 2>$null
        if ($LASTEXITCODE -ne 0 -or $denied -ne '401') { throw 'Protected route did not deny the unelevated client.' }
    }
    Write-Host 'Private release identity and health passed. Record actual device and administrator acceptance separately.'
}

function Invoke-PrivateHealthGate {
    try {
        Test-PrivateHealth ($Action -eq 'Rollback')
    } catch {
        if ($Action -ne 'Deploy' -or !$site.direct) { throw }
        Write-Host 'Candidate HTTPS verification failed. Restoring the retained direct container.'
        Invoke-OwnerOperation 'RollbackFailed'
        Test-PrivateHealth $true
        throw 'Candidate HTTPS verification failed. Previous direct container and private HTTPS verified.'
    }
}

Invoke-OwnerOperation $operation
if ($Action -in @('Deploy','Verify','Rollback')) { Invoke-PrivateHealthGate }
