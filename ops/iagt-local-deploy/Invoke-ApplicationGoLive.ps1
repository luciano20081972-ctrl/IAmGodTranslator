#requires -Version 7.2
[CmdletBinding()]
param(
    [ValidateSet('Inspect','Check','Deploy','Verify','Retire','Rollback','ResetIagtPassword')]
    [string] $Action = 'Inspect',
    [string] $SshTarget,
    [string] $Plan,
    [string] $ApprovedPlanSha256,
    [string] $ReceiptDirectory,
    [switch] $OperatorAcceptanceRecorded
)
$ErrorActionPreference = 'Stop'
if ($Action -eq 'Check' -and !$Plan) { $Action = 'Inspect' }
$ssh = (Get-Command ssh -CommandType Application | Select-Object -First 1).Source
if (!$SshTarget) { $SshTarget = Read-Host 'Existing trusted Ubuntu SSH alias or user@host' }
if ($SshTarget -cnotmatch '^[A-Za-z0-9][A-Za-z0-9_.-]*(?:@[A-Za-z0-9][A-Za-z0-9_.-]*)?$') {
    throw 'Use the existing trusted Ubuntu SSH alias or user@host.'
}

$planBytes = [byte[]]@()
$mutating = $Action -in @('Deploy','Retire','Rollback','ResetIagtPassword')
if ($Action -ne 'Inspect') {
    if (!$Plan) { throw 'Supply the protected application plan.' }
    $planBytes = [IO.File]::ReadAllBytes((Resolve-Path -LiteralPath $Plan).Path)
    if ($planBytes.Length -gt 8192) { throw 'Plan exceeds 8192 bytes.' }
    $hash = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($planBytes)).ToLowerInvariant()
    if ($mutating -and $hash -ne $ApprovedPlanSha256) { throw 'Exact owner-approved plan digest required.' }
    $localPlan = [Text.Encoding]::UTF8.GetString($planBytes) | ConvertFrom-Json
    if ($mutating -and $localPlan.ssh_target -cne $SshTarget) { throw 'SSH target differs from approved plan.' }
    if ($Action -eq 'Retire' -and !$OperatorAcceptanceRecorded) { throw 'Record functional operator acceptance before retirement.' }
    if ($mutating) {
        if (!$ReceiptDirectory) { throw 'Supply the protected folder with the approved evidence receipts.' }
        $receipts = @('backup_receipt','restore_receipt','data_authority_receipt','rollback_receipt','image_receipt')
        foreach ($receipt in $receipts) {
            $path = Join-Path $ReceiptDirectory "$receipt.txt"
            $actual = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant()
            if ($actual -cne $localPlan.$receipt) { throw "Approved evidence digest differs for $receipt." }
        }
    }
    Write-Host "Local plan SHA-256 $hash"
}

$origin = if ($Action -eq 'Inspect') { Read-Host 'Existing private IAGT HTTPS origin' } else { $localPlan.origin }
if ($origin -cnotmatch '^https://[a-z0-9][a-z0-9.-]+[.]ts[.]net(?::[0-9]{1,5})?$') {
    throw 'Use the current private Tailscale HTTPS origin without a trailing slash.'
}
$source = Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'go-live.py')
$sshOptions = @('-o','StrictHostKeyChecking=yes','-o','BatchMode=yes','-o','ConnectTimeout=8',
    '-o','ServerAliveInterval=15','-o','ServerAliveCountMax=3','-o','ForwardAgent=no','-o','ClearAllForwardings=yes')
$payload = [Convert]::ToBase64String($planBytes)
$curl = (Get-Command curl.exe -CommandType Application | Select-Object -First 1).Source

function Get-Health([string] $Url) {
    $result = & $curl -q --noproxy '*' -fsS --max-time 10 $Url
    if ($LASTEXITCODE -ne 0) { throw 'Private HTTPS health request failed.' }
    $result | ConvertFrom-Json
}
function Test-Iagt {
    $data = Get-Health "$origin/api/desktop/health"
    if ($data.ok -ne $true -or $data.database -cne 'reachable' -or
        $data.deployment_source_commit -cne '60d4c3dc0f6ef720107b2c2c0dbe79c034291197' -or
        $data.frontend_build_id -cne 'e1f98e0d98ef1744125ce0ce93cdb12e25b10609ca25f43c95ec0b587af9e1ae') {
        throw 'IAGT HTTPS returned unexpected health or release identity.'
    }
}
function Invoke-Ubuntu([string] $Stage) {
    $result = $source | & $ssh @sshOptions -T $SshTarget "python3 -I - $Stage $payload"
    if ($LASTEXITCODE -ne 0) {
        $result | Write-Host
        throw 'Ubuntu stage failed. Retain evidence locally and use the approved rollback decision.'
    }
    $result | Write-Host
    $result
}

if ($Action -eq 'Retire') {
    Test-Iagt
    $observed = Invoke-Ubuntu 'Verify'
}

if ($Action -eq 'ResetIagtPassword') {
    $buffer = [IO.MemoryStream]::new()
    try {
        $compressed = [IO.Compression.GZipStream]::new($buffer, [IO.Compression.CompressionLevel]::Optimal, $true)
        try { $compressed.Write([Text.Encoding]::UTF8.GetBytes($source)) }
        finally { $compressed.Dispose() }
        $program = [Convert]::ToBase64String($buffer.ToArray())
    } finally { $buffer.Dispose() }
    $remote = "python3 -I -c 'import base64,gzip;exec(gzip.decompress(base64.b64decode(`"$program`")))' $Action $payload"
    if ($remote.Length -gt 29000) { throw 'The protected reset plan is too large for the Windows SSH argument limit.' }
    & $ssh @sshOptions -t $SshTarget $remote
    if ($LASTEXITCODE -ne 0) { throw 'Administrator reset stopped. Inspect the protected local result.' }
} else {
    $observed = Invoke-Ubuntu $Action
}

if ($Action -eq 'Inspect') {
    $code = & $curl -q --noproxy '*' -sS -o NUL -w '%{http_code}' --max-time 10 "$origin/api/desktop/health"
    Write-Host "$origin/api/desktop/health HTTP $code"
}
if ($Action -in @('Deploy','Verify','Retire')) {
    Test-Iagt
    $options = @('-H','Content-Type: application/json','--data-binary','@-',"$origin/api/admin/login")
    $code = '{"password":""}' | & $curl -q --noproxy '*' -sS -o NUL -w '%{http_code}' --max-time 10 @options
    if ($LASTEXITCODE -ne 0 -or $code -ne '401') { throw 'Expected administrator HTTP 401. Stop before retirement.' }
    Write-Host 'Private HTTPS, qualified build, reachable database and administrator 401 checked. Verify valid login in the browser.'
}
