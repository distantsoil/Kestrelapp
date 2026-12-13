<#
.SYNOPSIS
    Rehearse the release's Windows test-profile signing on this PC.

.DESCRIPTION
    Does what the release's windows-sign-test job does, locally, with the operator's own Azure
    CLI login:
      1. builds the pinned signing kit from the same step in .github/workflows/release.yml
         (that file is the only source; the step is extracted at run time),
      2. runs that file's own kit check and metadata writer, both extracted by job and step name,
      3. builds the app folder (packaging/build_windows.ps1 -BuildOnly),
      4. signs Kestrel.exe and kestrel-cli.exe through packaging/sign_call.ps1,
      5. packs and signs the installer through the same sign_call.ps1,
      6. checks the four outputs with packaging/signature_check.ps1 in test mode.

    Test profile only, enforced twice:
      - -Profile must be given, must exactly equal -ExpectedTestProfile (case-sensitive), and
        must differ from the required -ProductionProfile;
      - -SpendSignatures also requires -ConfirmTestProfileType, passed only after the operator
        confirms in the Azure portal that the profile's type is Public Trust Test. This script
        does not call the Azure profile read: it is a CLI extension in preview with no documented
        output shape, so reading the type here would be a guess.

    Signing uses the operator's Azure CLI login. Run `az login` first. The script clears the
    AZURE_* EnvironmentCredential variables, the managed-identity variables (MSI_*, IDENTITY_*),
    AZURE_TOKEN_CREDENTIALS and the WINDOWS_CERT_* local-certificate variables in its own
    process. It does not claim to be the only credential the pinned client can see: the
    Azure.Identity assembly in that pinned client decides, and its version is printed.

    Expected result: the test certificate is not publicly trusted, so every signature reports
    UnknownError or NotTrusted with a timestamp, and dist\SIGNING-windows.txt says unsigned/test.
    That is a PASS. Any other result is a failure to read, not to retry.

    Without -SpendSignatures nothing is built, no Azure call is made and no signature is spent.
#>
[CmdletBinding()]
param(
    [string]$Endpoint = "",
    [string]$Account = "",
    [string]$Profile = "",
    [string]$ExpectedTestProfile = "",
    [string]$ProductionProfile = "",
    [switch]$ConfirmTestProfileType,
    [switch]$SpendSignatures,
    [switch]$MetadataOnly,
    [int]$Cap = 4,
    [string]$OutputDirectory = (Join-Path $env:USERPROFILE "Kestrel-signing-rehearsal"),
    [string]$Publisher = "rehearsal-test-profile",
    [string]$Python = "",
    [string]$AzCommand = "az"
)

$ErrorActionPreference = "Stop"
# Capture every parameter before any other code can assign a same-named variable. PowerShell
# variable names are case-insensitive, so a local $account would otherwise overwrite $Account.
$RehearsalEndpoint = $Endpoint
$RehearsalAccount = $Account
$RehearsalTestProfile = $Profile
$RehearsalExpectedTestProfile = $ExpectedTestProfile
$RehearsalProductionProfile = $ProductionProfile
$RehearsalCap = $Cap
$RehearsalPublisher = $Publisher
$RehearsalPython = $Python
$Repo = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Workflow = Join-Path $Repo ".github\workflows\release.yml"
$SignCall = Join-Path $Repo "packaging\sign_call.ps1"
$SignatureCheck = Join-Path $Repo "packaging\signature_check.ps1"
$BuildWindows = Join-Path $Repo "packaging\build_windows.ps1"
$HardCap = 6

# The three workflow steps this rehearsal reuses: job name, then step name from release.yml.
$KitJob = "windows-tools"
$KitStep = "Fetch SignTool, the Artifact Signing dlib and Inno Setup"
$SignJob = "windows-sign-test"
$KitCheckStep = "Verify every binary in the signing kit before the login"
$MetadataStep = "Write the signing metadata"

function Get-WorkflowStepRun {
    param(
        [Parameter(Mandatory = $true)][string]$JobName,
        [Parameter(Mandatory = $true)][string]$StepName
    )
    $lines = Get-Content -LiteralPath $Workflow
    $jobStart = -1
    $jobCount = 0
    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($lines[$i] -match ('^  ' + [regex]::Escape($JobName) + ':\s*$')) {
            $jobCount++
            $jobStart = $i
        }
    }
    if ($jobCount -ne 1) { throw "job '$JobName' was found $jobCount time(s) in $Workflow; exactly one is required" }
    $jobEnd = $lines.Count
    for ($i = $jobStart + 1; $i -lt $lines.Count; $i++) {
        if ($lines[$i] -match '^  [A-Za-z0-9_-]+:\s*$') { $jobEnd = $i; break }
    }
    $stepStarts = @()
    for ($i = $jobStart + 1; $i -lt $jobEnd; $i++) {
        if ($lines[$i] -match ('^\s*- name: ' + [regex]::Escape($StepName) + '\s*$')) {
            $stepStarts += $i
        }
    }
    if ($stepStarts.Count -ne 1) {
        throw "step '$StepName' was found $($stepStarts.Count) time(s) in job '$JobName'; exactly one is required"
    }
    $runStarts = @()
    for ($i = $stepStarts[0] + 1; $i -lt $jobEnd; $i++) {
        if ($lines[$i] -match '^\s*run: \|\s*$') { $runStarts += $i }
        if ($lines[$i] -match '^\s*- (name|uses):') { break }
    }
    if ($runStarts.Count -ne 1) {
        throw "step '$StepName' in job '$JobName' has $($runStarts.Count) 'run: |' blocks; exactly one is required"
    }
    $body = @()
    $indent = -1
    for ($i = $runStarts[0] + 1; $i -lt $jobEnd; $i++) {
        if ($lines[$i] -match '^\s*$') { $body += ""; continue }
        if ($indent -lt 0) {
            if ($lines[$i] -notmatch '^(\s+)') { break }
            $indent = $Matches[1].Length
        }
        if ($lines[$i] -match '^(\s+)') {
            if ($Matches[1].Length -lt $indent) { break }
        } else {
            break
        }
        $body += $lines[$i].Substring($indent)
    }
    return ($body -join "`n")
}

function Clear-AzureSigningEnvironment {
    # EnvironmentCredential, managed identity and the local-certificate fallback must not see a
    # value from the operator's shell. AZURE_CONFIG_DIR is left as it is and printed instead.
    foreach ($name in @(
            "AZURE_CLIENT_ID",
            "AZURE_TENANT_ID",
            "AZURE_CLIENT_SECRET",
            "AZURE_CLIENT_CERTIFICATE_PATH",
            "AZURE_CLIENT_CERTIFICATE_PASSWORD",
            "AZURE_USERNAME",
            "AZURE_PASSWORD",
            "AZURE_FEDERATED_TOKEN_FILE",
            "AZURE_AUTHORITY_HOST",
            "AZURE_SUBSCRIPTION_ID",
            "AZURE_TOKEN_CREDENTIALS",
            "MSI_ENDPOINT",
            "MSI_SECRET",
            "IDENTITY_ENDPOINT",
            "IDENTITY_HEADER",
            "WINDOWS_CERT_PFX_BASE64",
            "WINDOWS_CERT_PASSWORD"
        )) {
        Remove-Item -Path "Env:$name" -ErrorAction SilentlyContinue
    }
}

function Assert-RehearsalProfile {
    param([string]$TestProfile, [string]$Expected, [string]$ProdProfile)
    if (-not $TestProfile.Trim()) {
        throw "refusing: -Profile is empty; give the Public Trust Test profile name (Kestrel-Test)"
    }
    if (-not $Expected.Trim()) {
        throw "refusing: -ExpectedTestProfile is empty; type the same test profile name twice"
    }
    if (-not $ProdProfile.Trim()) {
        throw "refusing: -ProductionProfile is empty; give the production profile name so it can be refused"
    }
    if ($TestProfile -cne $Expected) {
        throw "refusing: -Profile '$TestProfile' does not exactly match -ExpectedTestProfile '$Expected'"
    }
    if ($TestProfile.Trim() -eq $ProdProfile.Trim()) {
        throw "refusing: '$TestProfile' is the production profile; this rehearsal runs the test profile only"
    }
}

function Assert-AccountName {
    param([string]$Value)
    if ($Value -notmatch '^[A-Za-z0-9-]{3,24}$') {
        throw "refusing: -Account '$Value' is not a plain Artifact Signing account name (3 to 24 letters, digits or hyphens); it must not be an az object or contain '@', '{', '=' or ';'"
    }
}

function Resolve-RehearsalPython {
    param([string]$Requested)
    if ($Requested) {
        $command = Get-Command $Requested -ErrorAction SilentlyContinue
        if (-not $command) { throw "-Python '$Requested' was not found" }
        return $command.Source
    }
    $venvPython = Join-Path $Repo ".venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $venvPython -PathType Leaf) { return $venvPython }
    throw "no project environment at $venvPython; run 'uv sync --extra dev' first, or pass -Python <path to the project python>"
}

function Assert-OutputDirectory {
    param([string]$Path)
    if ($Path -match '^[\\/]{2}') {
        throw "refusing: -OutputDirectory '$Path' is a UNC path; use a local fixed drive"
    }
    $full = [IO.Path]::GetFullPath($Path)
    $repo = $Repo.TrimEnd("\")
    if ($full.TrimEnd("\") -eq $repo -or $full.StartsWith($repo + "\", [StringComparison]::OrdinalIgnoreCase)) {
        throw "refusing: -OutputDirectory '$Path' is inside the repository; the output is private and must stay outside it"
    }
    foreach ($root in @($env:OneDrive, $env:OneDriveCommercial, $env:OneDriveConsumer)) {
        if ($root -and $full.StartsWith([IO.Path]::GetFullPath($root), [StringComparison]::OrdinalIgnoreCase)) {
            throw "refusing: -OutputDirectory '$Path' is in OneDrive; pick a local, unsynced folder"
        }
    }
    if ($full -match '\\OneDrive(\\|$)') {
        throw "refusing: -OutputDirectory '$Path' is in OneDrive; pick a local, unsynced folder"
    }
    try {
        $drive = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($full))
        if ($drive.DriveType -eq [IO.DriveType]::Network) {
            throw "refusing: -OutputDirectory '$Path' is on a network drive; pick a local fixed drive"
        }
    } catch [ArgumentException] {
        # An unresolvable root is judged by the checks above and below, not guessed here.
    }
    $cursor = if (Test-Path -LiteralPath $full) { $full } else { Split-Path -Parent $full }
    while ($cursor) {
        if (Test-Path -LiteralPath $cursor) {
            $item = Get-Item -LiteralPath $cursor -Force
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw "refusing: -OutputDirectory '$Path' passes through a junction or reparse point at $cursor"
            }
        }
        $parent = Split-Path -Parent $cursor
        if (-not $parent -or $parent -eq $cursor) { break }
        $cursor = $parent
    }
    if (Test-Path -LiteralPath $full) {
        if (-not (Get-Item -LiteralPath $full -Force).PSIsContainer) {
            throw "refusing: -OutputDirectory '$Path' is a file, not a directory"
        }
        if (@(Get-ChildItem -LiteralPath $full -Force).Count -gt 0) {
            throw "refusing: -OutputDirectory '$Path' is not empty; use a fresh folder each run"
        }
    }
    return $full
}

function Assert-FreshCounter {
    param([string]$Path)
    if (Test-Path -LiteralPath $Path) {
        throw "refusing: the signing counter already exists at $Path; use a fresh output directory"
    }
}

function Invoke-WorkflowStep {
    param([string]$JobName, [string]$StepName, [string]$FileStem)
    if (-not $env:RUNNER_TEMP) { throw "RUNNER_TEMP is not set" }
    $run = Get-WorkflowStepRun -JobName $JobName -StepName $StepName
    $path = Join-Path $env:RUNNER_TEMP "$FileStem.ps1"
    # GitHub's pwsh shell stops on the first error; the child script needs the same preference.
    $scriptText = "`$ErrorActionPreference = 'Stop'`n" + $run
    Set-Content -LiteralPath $path -Value $scriptText -Encoding utf8
    Write-Host "extracted step '$StepName' from job '$JobName'"
    & pwsh -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $path
    if ($LASTEXITCODE -ne 0) { throw "workflow step '$StepName' (job '$JobName') failed (exit $LASTEXITCODE)" }
}

function Write-SigningMetadata {
    param([string]$ExpectedEndpoint, [string]$ExpectedAccount, [string]$ExpectedProfile)
    # The expected values arrive as literal strings captured at the top of the script, never as
    # a variable that az parsing or another block can overwrite.
    Assert-AccountName $ExpectedAccount
    $metaDir = Join-Path $env:RUNNER_TEMP "signing-meta"
    $metaPath = Join-Path $metaDir "metadata.json"
    if (Test-Path -LiteralPath $metaPath) { Remove-Item -LiteralPath $metaPath -Force }
    $env:SIGN_ENDPOINT = $ExpectedEndpoint
    $env:SIGN_ACCOUNT = $ExpectedAccount
    $env:SIGN_PROFILE = $ExpectedProfile
    Invoke-WorkflowStep -JobName $SignJob -StepName $MetadataStep -FileStem "metadata"
    if (-not (Test-Path -LiteralPath $metaPath)) { throw "the metadata step wrote no file at $metaPath" }
    try {
        $meta = Get-Content -LiteralPath $metaPath -Raw | ConvertFrom-Json
    } catch {
        throw "cannot read back the signing metadata at $metaPath`: $($_.Exception.Message)"
    }
    if ($meta.Endpoint -cne $ExpectedEndpoint) {
        throw "metadata readback: Endpoint is '$($meta.Endpoint)', expected '$ExpectedEndpoint'"
    }
    if ($meta.CodeSigningAccountName -cne $ExpectedAccount) {
        throw "metadata readback: CodeSigningAccountName is '$($meta.CodeSigningAccountName)', expected '$ExpectedAccount'"
    }
    if ($meta.CodeSigningAccountName -notmatch '^[A-Za-z0-9-]{3,24}$') {
        throw "metadata readback: CodeSigningAccountName '$($meta.CodeSigningAccountName)' is not a plain account name"
    }
    if ($meta.CertificateProfileName -cne $ExpectedProfile) {
        throw "metadata readback: CertificateProfileName is '$($meta.CertificateProfileName)', expected '$ExpectedProfile'"
    }
    return $metaPath
}

function Invoke-SignFiles {
    param([string[]]$Files)
    foreach ($file in $Files) {
        Write-Host "==> signing $file"
        & $SignCall $file
        if ($LASTEXITCODE -ne 0) { throw "sign_call.ps1 failed for $file" }
    }
}

function Assert-OutputsExist {
    param([string[]]$Files)
    foreach ($file in $Files) {
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
            throw "the signed output is missing: $file"
        }
    }
}

function Test-RehearsalOutputs {
    param([string[]]$Files, [string]$Publisher)
    # Test mode judges status and timestamp only; the publisher is a diagnostics label, but
    # signature_check.ps1 declares it Mandatory and rejects an empty string in every mode.
    Assert-OutputsExist $Files
    if (-not $Publisher.Trim()) {
        throw "refusing: -Publisher is empty; test mode uses it only as a diagnostics label, and the shared rule needs a non-empty value"
    }
    . $SignatureCheck
    $bad = @()
    foreach ($path in $Files) {
        $problem = Get-KestrelSignatureProblem -Path $path -Mode test -Publisher $Publisher
        if ($problem) { $bad += $problem }
    }
    if ($bad.Count -gt 0) {
        $bad | ForEach-Object { Write-Host $_ }
        throw "$($bad.Count) signed file(s) failed the test-mode check; read the output, do not retry"
    }
}

function Assert-AzureLogin {
    Clear-AzureSigningEnvironment
    $configDir = if ($env:AZURE_CONFIG_DIR) { $env:AZURE_CONFIG_DIR } else { "<default>" }
    Write-Host "Azure CLI config directory: $configDir"

    Write-Host "==> checking the Azure CLI login (az account show)"
    $azAccountJson = & $AzCommand account show --output json
    if ($LASTEXITCODE -ne 0 -or -not $azAccountJson) {
        throw "az is not logged in: run 'az login' first, then run this rehearsal again"
    }
    try {
        # Not $account: that would overwrite the $Account parameter (PowerShell names are
        # case-insensitive), and the metadata would be written with the az object.
        $azAccountInfo = $azAccountJson | ConvertFrom-Json
    } catch {
        throw "could not read 'az account show' output: $($_.Exception.Message)"
    }
    $tenant = $azAccountInfo.tenantId
    $userName = $azAccountInfo.user.name
    $userType = $azAccountInfo.user.type
    if ($userType -ne "user") {
        throw "refusing: az is signed in as '$userType' ($userName); sign in with 'az login' as your own user"
    }
    $userObjectId = & $AzCommand ad signed-in-user show --query id --output tsv
    if ($LASTEXITCODE -ne 0 -or -not $userObjectId) {
        throw "could not read your user object id (az ad signed-in-user show); check the tenant and user in the portal before signing"
    }
    Write-Host "Azure CLI: tenant $tenant; user $userName; object id $userObjectId; type $userType"
    Write-Host "az account show does not pin the user and does not decide which credential the dlib uses; compare the tenant and object id above with the portal."
    return [pscustomobject]@{ Tenant = $tenant; User = $userName; ObjectId = $userObjectId; Type = $userType }
}

function Invoke-Main {
    Assert-RehearsalProfile -TestProfile $RehearsalTestProfile -Expected $RehearsalExpectedTestProfile -ProdProfile $RehearsalProductionProfile
    $out = Assert-OutputDirectory $OutputDirectory

    Write-Host "Rehearsal inputs:"
    Write-Host "  endpoint: $RehearsalEndpoint"
    Write-Host "  account:  $RehearsalAccount"
    Write-Host "  profile:  $RehearsalTestProfile (must be Public Trust Test)"
    Write-Host "  production profile refused: $RehearsalProductionProfile"
    Write-Host "Private rehearsal output: $out (outside the repository; do not share it)"

    if (-not $SpendSignatures -and -not $MetadataOnly) {
        Write-Host "Rehearsal plan (no Azure call, no signature spent, nothing built):"
        Write-Host "  would sign: dist\Kestrel\Kestrel.exe, dist\Kestrel\kestrel-cli.exe, the installer and its uninstaller"
        Write-Host "  signatures: 4 (cap $RehearsalCap; hard maximum $HardCap; each call is an attempt, no automatic retry)"
        Write-Host "  profile type: not read by this script; confirm Public Trust Test in the Azure portal and pass -ConfirmTestProfileType"
        Write-Host "Run again with -SpendSignatures -ConfirmTestProfileType to build, sign and check."
        return
    }

    if (-not $RehearsalEndpoint.Trim()) { throw "-Endpoint is empty; give the Artifact Signing endpoint" }
    if (-not $RehearsalAccount.Trim()) { throw "-Account is empty; give the Artifact Signing account name" }
    Assert-AccountName $RehearsalAccount

    if (-not $MetadataOnly) {
        if (-not $ConfirmTestProfileType) {
            throw "refusing: pass -ConfirmTestProfileType only after confirming in the Azure portal that '$RehearsalTestProfile' is a Public Trust Test profile (this script does not guess the profile type)"
        }
        if ($RehearsalCap -gt $HardCap) { throw "refusing: -Cap $RehearsalCap is above the fixed maximum of $HardCap" }
        if ($RehearsalCap -lt 4) { throw "refusing: -Cap $RehearsalCap is too low for the 4 signatures this rehearsal spends" }
        if (-not $RehearsalPublisher.Trim()) {
            throw "refusing: -Publisher is empty; test mode uses it only as a diagnostics label, and the shared rule needs a non-empty value"
        }
    }

    $login = Assert-AzureLogin

    New-Item -ItemType Directory -Force -Path $out | Out-Null
    $work = Join-Path $out "work"
    New-Item -ItemType Directory -Force -Path $work | Out-Null
    $env:RUNNER_TEMP = $work

    if ($MetadataOnly) {
        Write-Host "==> writing and reading back the signing metadata (no signature spent)"
        $metaOnlyPath = Write-SigningMetadata -ExpectedEndpoint $RehearsalEndpoint -ExpectedAccount $RehearsalAccount -ExpectedProfile $RehearsalTestProfile
        $written = Get-Content -LiteralPath $metaOnlyPath -Raw
        Write-Host "metadata written and read back at $metaOnlyPath"
        Write-Host $written
        Write-Host "Metadata-only check passed; no signature was spent."
        return
    }

    $counter = Join-Path $out "signing-calls.txt"
    Assert-FreshCounter $counter

    Start-Transcript -Path (Join-Path $out "rehearsal.log") | Out-Null
    try {
        $pythonPath = Resolve-RehearsalPython $RehearsalPython
        Write-Host "Python: $pythonPath"
        $env:PYTHON = $pythonPath
        $kit = Join-Path $work "kit"

        Write-Host "==> fetching the pinned signing kit (job $KitJob)"
        Invoke-WorkflowStep -JobName $KitJob -StepName $KitStep -FileStem "kit"
        if (-not (Test-Path -LiteralPath (Join-Path $kit "inno\ISCC.exe"))) {
            throw "the signing kit is not at $kit after the fetch step"
        }

        Write-Host "==> checking every binary in the signing kit (job $SignJob)"
        Invoke-WorkflowStep -JobName $SignJob -StepName $KitCheckStep -FileStem "kit-check"

        $identityDll = Join-Path $kit "dlib\Azure.Identity.dll"
        if (Test-Path -LiteralPath $identityDll) {
            $assembly = [Reflection.AssemblyName]::GetAssemblyName($identityDll).Version
            $fileVersion = (Get-Item -LiteralPath $identityDll).VersionInfo.FileVersion
            Write-Host "pinned client Azure.Identity: assembly $assembly, file $fileVersion (that client decides which credential it uses)"
        }

        Write-Host "==> writing and reading back the signing metadata"
        $meta = Write-SigningMetadata -ExpectedEndpoint $RehearsalEndpoint -ExpectedAccount $RehearsalAccount -ExpectedProfile $RehearsalTestProfile

        $env:KESTREL_SIGNTOOL = Join-Path $kit "signtool\signtool.exe"
        $env:KESTREL_SIGN_DLIB = Join-Path $kit "dlib\Azure.CodeSigning.Dlib.dll"
        $env:KESTREL_SIGN_META = $meta
        $env:KESTREL_SIGN_COUNTER = $counter
        $env:KESTREL_SIGN_CAP = [string]$RehearsalCap
        $env:KESTREL_REHEARSAL_UNINSTALLER_COPY = Join-Path $out "uninstaller.exe"
        foreach ($name in @("KESTREL_SIGNTOOL", "KESTREL_SIGN_DLIB", "KESTREL_SIGN_META")) {
            $value = (Get-Item -Path "Env:$name").Value
            if (-not (Test-Path -LiteralPath $value)) { throw "the signing kit is missing $name = $value" }
        }

        Write-Host "==> building the app folder (build_windows.ps1 -BuildOnly)"
        & $BuildWindows -BuildOnly
        $dist = Join-Path $Repo "dist\Kestrel"
        $appFiles = @((Join-Path $dist "Kestrel.exe"), (Join-Path $dist "kestrel-cli.exe"))
        Assert-OutputsExist $appFiles
        Invoke-SignFiles -Files $appFiles

        Write-Host "==> packing and signing the installer (build_windows.ps1 -SkipBuild)"
        $kitIscc = Join-Path $kit "inno\ISCC.exe"
        if (-not (Test-Path -LiteralPath $kitIscc -PathType Leaf)) { throw "the checked kit has no ISCC.exe at $kitIscc" }
        Write-Host "compiler: $kitIscc (from the checked kit, not PATH)"
        $env:KESTREL_INNO_SIGNTOOL = ('powershell.exe -NoProfile -ExecutionPolicy Bypass -File $q{0}$q $f' -f $SignCall)
        & $BuildWindows -SkipBuild -IsccPath $kitIscc

        $installers = @(Get-ChildItem -Path (Join-Path $Repo "dist") -File -Filter "Kestrel-Setup-*.exe")
        if ($installers.Count -ne 1) { throw "found $($installers.Count) installers in dist; expected exactly one" }
        $uninstaller = Join-Path $out "uninstaller.exe"
        $expected = @($appFiles[0], $appFiles[1], $installers[0].FullName, $uninstaller)
        Assert-OutputsExist $expected
        $calls = @(Get-Content -LiteralPath $counter | Where-Object { $_.Trim() })
        if ($calls.Count -ne 4) { throw "expected 4 signing calls, the counter recorded $($calls.Count)" }

        Write-Host "==> checking the four outputs (signature_check.ps1, test mode)"
        Test-RehearsalOutputs -Files $expected -Publisher $RehearsalPublisher

        $marker = "windows: unsigned: built with the Artifact Signing test profile, which Windows does not trust; a version tag signs with the public profile"
        Set-Content -Path (Join-Path $Repo "dist\SIGNING-windows.txt") -Value $marker
        Set-Content -Path (Join-Path $out "SIGNING-windows.txt") -Value $marker
        Write-Host "PASS: 4 test-profile signatures, none publicly trusted; the marker says unsigned/test."
        Write-Host "PRIVATE: the console and $out\rehearsal.log contain the certificate subject (legal name, city, state). Do not paste either into a public place."
        Write-Host "The signed executables, installer and dist\SIGNING-windows.txt also exist under $Repo\dist (build output)."
        Write-Host "Private rehearsal output: $out"
    } finally {
        Stop-Transcript -ErrorAction SilentlyContinue | Out-Null
    }
}

if ($MyInvocation.InvocationName -ne ".") {
    Invoke-Main
}
