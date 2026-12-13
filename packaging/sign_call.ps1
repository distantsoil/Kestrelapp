<#
.SYNOPSIS
    Sign one file for Inno Setup and count it.

.DESCRIPTION
    Inno Setup's SignTool command calls this once for each file it signs (the installer and the
    uninstaller). It records the attempt in a counter file BEFORE it calls SignTool, so a signing
    request that fails or is retried still counts, then runs SignTool with the Artifact Signing
    dlib. kestrel.iss sets SignToolRetryCount to 0, so Inno does not retry on its own.

    Environment (set by the release job, never a secret):
      KESTREL_SIGNTOOL        full path to signtool.exe
      KESTREL_SIGN_DLIB       full path to Azure.CodeSigning.Dlib.dll
      KESTREL_SIGN_META       full path to the metadata.json for the account and profile
      KESTREL_SIGN_COUNTER    a file this script appends one line to for each signing attempt
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)][string]$File
)

$ErrorActionPreference = "Stop"
foreach ($name in @("KESTREL_SIGNTOOL", "KESTREL_SIGN_DLIB", "KESTREL_SIGN_META", "KESTREL_SIGN_COUNTER")) {
    if (-not (Get-Item -Path "Env:$name" -ErrorAction SilentlyContinue)) { throw "$name is not set" }
}
if ($env:KESTREL_SIGN_CAP) {
    # The local rehearsal sets a hard budget; the release jobs do not, so their behavior is
    # unchanged. Count and append under one named mutex so two callers cannot both pass the cap
    # check. The name is derived from the counter path; Local\ needs no privilege. This file is
    # run by Inno Setup through powershell.exe (Windows PowerShell 5.1), so use only 5.1 APIs:
    # no [Convert]::ToHexString and no [SHA256]::HashData.
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $hash = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($env:KESTREL_SIGN_COUNTER.ToLowerInvariant()))
    } finally {
        $sha.Dispose()
    }
    $suffix = [BitConverter]::ToString($hash).Replace("-", "").Substring(0, 16)
    $mutex = [Threading.Mutex]::new($false, "Local\KestrelSignCounter-$suffix")
    $held = $false
    try {
        $held = $mutex.WaitOne([TimeSpan]::FromSeconds(30))
        if (-not $held) { throw "timed out waiting for the signing counter lock at $env:KESTREL_SIGN_COUNTER" }
        $cap = [int]$env:KESTREL_SIGN_CAP
        $used = 0
        if (Test-Path -LiteralPath $env:KESTREL_SIGN_COUNTER) {
            $used = @(Get-Content -LiteralPath $env:KESTREL_SIGN_COUNTER | Where-Object { $_.Trim() }).Count
        }
        if ($used -ge $cap) {
            throw "the signing budget of $cap call(s) is used up; refusing to spend another signature on $File"
        }
        Add-Content -Path $env:KESTREL_SIGN_COUNTER -Value $File
    } finally {
        if ($held) { $mutex.ReleaseMutex() }
        $mutex.Dispose()
    }
} else {
    Add-Content -Path $env:KESTREL_SIGN_COUNTER -Value $File
}
& $env:KESTREL_SIGNTOOL sign /fd SHA256 /tr http://timestamp.acs.microsoft.com /td SHA256 `
    /dlib $env:KESTREL_SIGN_DLIB /dmdf $env:KESTREL_SIGN_META $File
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
if ($env:KESTREL_REHEARSAL_UNINSTALLER_COPY -and (Split-Path -Leaf $File) -match '^uninst\.e(32|64)\.tmp$') {
    # Inno 6.7.1 names the temporary uninstaller uninst.e32.tmp / uninst.e64.tmp and deletes it
    # after reading the signature (Compiler.SetupCompiler.pas, SignSetupMemoryFile). Keep the
    # signed bytes for the rehearsal's post-check; inert unless the rehearsal sets the path.
    Copy-Item -LiteralPath $File -Destination $env:KESTREL_REHEARSAL_UNINSTALLER_COPY -Force
}
Write-Host "signing call: $File"
