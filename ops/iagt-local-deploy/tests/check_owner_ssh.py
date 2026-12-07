"""Exercise PowerShell native argv across the OpenSSH remote-shell boundary."""

import base64
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

OPS = Path(__file__).resolve().parents[1]
SYNTHETIC = b"fixture-'quote-$percent%!"


def main():
    shell = os.environ.get("TEST_PWSH") or "pwsh"
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        receiver = root / "receive.py"
        receiver.write_text("""import base64, shlex, subprocess, sys
args = shlex.split(sys.argv[1])
assert args[:4] == ["sudo", "-n", "python3", "-I"]
assert len(args) == 10 and args[4] == "-c"
assert all("fixture-" not in value for value in sys.argv + args)
payload = sys.stdin.buffer.read()
assert payload not in base64.b64decode(args[6])
outcome = subprocess.run([sys.executable, *args[3:]], input=payload, capture_output=True)
assert payload not in outcome.stdout + outcome.stderr
assert outcome.returncode == 0 and outcome.stdout.strip() == b"ready", outcome.stderr
print("PASS encoded Python and separate credential stdin through PowerShell native arguments")
""", encoding="utf-8")
        content = ("import hashlib, sys\n"
                   "assert sys.argv[2:] == ['create', 'cGxhbg==', '" + "a"*64 + "']\n"
                   "assert hashlib.sha256(sys.stdin.buffer.read()).hexdigest() == '" +
                   hashlib.sha256(SYNTHETIC).hexdigest() + "'\n"
                   "print('ready')\n")
        encoded = base64.b64encode(content.encode()).decode()
        # Compile and call the real launcher function on Windows or POSIX PowerShell.
        script = root / "check.ps1"
        script.write_text("""
param($Launcher, $Python, $Receiver, $Encoded)
$ErrorActionPreference = 'Stop'
$t = $null; $e = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($Launcher,[ref]$t,[ref]$e)
if ($e.Count) { throw 'Launcher parse failed.' }
$definition = $ast.Find({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and
    $node.Name -eq 'New-CredentialRemoteCommand' }, $false)
. ([scriptblock]::Create($definition.Extent.Text))
$line = New-CredentialRemoteCommand $Encoded 'create' 'cGxhbg==' ('a' * 64)
$info = [Diagnostics.ProcessStartInfo]::new($Python)
$info.UseShellExecute = $false
$info.RedirectStandardInput = $true
$info.RedirectStandardOutput = $true
$info.RedirectStandardError = $true
$info.ArgumentList.Add($Receiver)
$info.ArgumentList.Add($line)
$p = [Diagnostics.Process]::Start($info)
[Console]::OpenStandardInput().CopyTo($p.StandardInput.BaseStream)
$p.StandardInput.Close()
$out = $p.StandardOutput.ReadToEnd()
$err = $p.StandardError.ReadToEnd()
$p.WaitForExit()
if ($p.ExitCode) { throw $err }
$out
$gate = $ast.Find({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and
    $node.Name -eq 'Invoke-PrivateHealthGate' }, $false)
. ([scriptblock]::Create($gate.Extent.Text))
$Action = 'Deploy'
$site = @{ direct = @{ candidate = 'fixture' } }
$script:events = [Collections.Generic.List[string]]::new()
function Test-PrivateHealth([bool] $Prior) {
    $script:events.Add("health-$Prior")
    if (!$Prior) { throw 'fixture failed HTTPS' }
}
function Invoke-OwnerOperation([string] $Verb) { $script:events.Add($Verb) }
try { Invoke-PrivateHealthGate; throw 'Failed HTTPS unexpectedly passed.' }
catch { if ($_.Exception.Message -notmatch 'Previous direct container and private HTTPS verified') { throw } }
if (($script:events -join ',') -cne 'health-False,RollbackFailed,health-True') { throw 'Failed HTTPS recovery differed.' }
Write-Host 'PASS failed HTTPS invokes immediate rollback and verifies the retained release.'
""", encoding="utf-8")
        result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-File", str(script),
                                 str(OPS / "Invoke-IagtPrivateOwner.ps1"), sys.executable, str(receiver), encoded],
                                input=SYNTHETIC, capture_output=True, timeout=30)
        assert SYNTHETIC not in result.stdout + result.stderr
        assert result.returncode == 0, (result.stdout + result.stderr).decode(errors="replace")
        print(result.stdout.decode().strip())


if __name__ == "__main__":
    main()
