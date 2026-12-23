"""The local Windows signing rehearsal (packaging/sign_rehearsal.ps1), tested without Azure.

The script is operator tooling for the owner's PC. These tests execute it with fake az and
signtool commands, so nothing here calls Azure, downloads a kit, or signs a file with a
certificate.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.sign_guard import block_builds_and_downloads

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "packaging" / "sign_rehearsal.ps1"
SIGN_CALL = ROOT / "packaging" / "sign_call.ps1"
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
DIST = ROOT / "dist"

# A deliberate platform skip under a reserved decision (D-TEST-1023): it skips only off Windows
# (the Mac mini), and the Windows gate runs every one of these tests natively.
pytestmark = pytest.mark.skipif(
    os.name != "nt",
    reason="the rehearsal runs the Windows signing tools; skipped only where os.name is not nt, "
    "and Windows runs all of them (D-TEST-1023)",
)



@pytest.fixture(autouse=True)
def _never_build_or_download(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """A regressed script must fail here, not start a real build or download (D-TEST-20201)."""
    block_builds_and_downloads(monkeypatch, tmp_path_factory.mktemp("no-build"))


_USER = '{"tenantId":"tenant-1","user":{"name":"owner@example","type":"user"}}'
_SERVICE_PRINCIPAL = (
    '{"tenantId":"tenant-1","user":{"name":"sp@example","type":"servicePrincipal"}}'
)


def _pwsh() -> str:
    pwsh = shutil.which("pwsh")
    assert pwsh, "pwsh is required to execute the rehearsal script"
    return pwsh


def _write_cmd(path: Path, lines: list[str]) -> Path:
    path.write_text("@echo off\r\n" + "\r\n".join(lines) + "\r\n", encoding="utf-8")
    return path


def _fake_az(
    directory: Path,
    *,
    payload: str = _USER,
    record: Path | None = None,
    exit_code: int = 0,
    object_id: str = "user-object-id",
    object_id_exit: int = 0,
) -> Path:
    lines = ["param([Parameter(ValueFromRemainingArguments=$true)][string[]]$Rest)"]
    if record is not None:
        lines.append(
            f'Set-Content -LiteralPath "{record}" -Value @('
            '"AZURE_CLIENT_ID=[$env:AZURE_CLIENT_ID]",'
            '"AZURE_TENANT_ID=[$env:AZURE_TENANT_ID]",'
            '"MSI_SECRET=[$env:MSI_SECRET]",'
            '"IDENTITY_HEADER=[$env:IDENTITY_HEADER]",'
            '"AZURE_TOKEN_CREDENTIALS=[$env:AZURE_TOKEN_CREDENTIALS]")'
        )
    lines.append(
        'if ($Rest.Count -ge 1 -and $Rest[0] -eq "ad") '
        + f"{{ Write-Output '{object_id}'; exit {object_id_exit} }}"
    )
    if exit_code == 0:
        lines.append(f"Write-Output '{payload}'")
    lines.append(f"exit {exit_code}")
    path = directory / "az.ps1"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _fake_signtool(directory: Path, record: Path) -> Path:
    # Two calls run at once (the cap only serializes the count), and a second cmd.exe appending
    # to the open record is INFERRED to fail with a sharing error and lose its line (never
    # captured): retry that append (D-TEST-3330). The pause is a counted loop, not a command
    # that PATH might not hold.
    return _write_cmd(
        directory / "signtool.cmd",
        [
            "set tries=0",
            ":again",
            f'echo %*>>"{record}" && exit /b 0',
            "set /a tries+=1",
            "if %tries% geq 200 exit /b 1",
            "for /l %%i in (1,1,3000) do @rem",
            "goto again",
        ],
    )


# PowerShell 7 wraps an error message at about 120 characters and indents the continuation with
# spaces and a "|". The wrap point depends on the worktree path, so a test that matched a phrase
# could fail only under a deep red-first scratch path. Flatten the wrap once, here, for every
# helper that captures pwsh output.
_WRAP = re.compile(r"\r?\n[ \t]*\|?[ \t]*")
# PowerShell colours its errors with escape codes, and puts them at each wrap point, so the
# codes go first or the wrap pattern no longer sees the line break (D-GATE-3354).
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _flatten(text: str) -> str:
    return _WRAP.sub(" ", _ANSI.sub("", text))


def _run_process(
    args: list[str], env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    environment = dict(os.environ)
    environment.update(env or {})
    return subprocess.run(  # noqa: S603
        [
            _pwsh(),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(SCRIPT),
            *args,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=environment,
    )


def _run(args: list[str], env: dict[str, str] | None = None) -> tuple[int, str]:
    done = _run_process(args, env)
    return done.returncode, _flatten(done.stdout + done.stderr)


def _run_raw(args: list[str], env: dict[str, str] | None = None) -> tuple[int, str, str]:
    """The unflattened streams, for a test that needs to inspect the raw wrap."""
    done = _run_process(args, env)
    return done.returncode, done.stdout, done.stderr


def test_pwsh_output_wrap_is_flattened():
    wrapped = "refusing: ... is inside the\n     | repository; keep it out"
    assert _flatten(wrapped) == "refusing: ... is inside the repository; keep it out"


def test_pwsh_output_wrap_is_flattened_when_the_error_is_coloured():
    wrapped = (
        "\x1b[31;1mException: \x1b[0mC:\\x\\s.ps1:204\x1b[0m \x1b[31;1m...is inside the\x1b[0m\n"
        "\x1b[36;1m     | \x1b[31;1mrepository; the output is private\x1b[0m "
    )
    assert "inside the repository; the output" in _flatten(wrapped)


def _base_args(output: Path, az: Path, *, spend: bool = False) -> list[str]:
    args = [
        "-Endpoint",
        "https://example.invalid",
        "-Account",
        "Kestrelapp",
        "-Profile",
        "Kestrel-Test",
        "-ExpectedTestProfile",
        "Kestrel-Test",
        "-ProductionProfile",
        "Kestrel",
        "-OutputDirectory",
        str(output),
        "-AzCommand",
        str(az),
    ]
    if spend:
        args += ["-SpendSignatures", "-ConfirmTestProfileType"]
    return args


def test_refuses_the_production_profile(tmp_path: Path):
    az = _fake_az(tmp_path)
    args = _base_args(tmp_path / "out", az)
    args[args.index("-Profile") + 1] = "Kestrel"
    args[args.index("-ExpectedTestProfile") + 1] = "Kestrel"
    code, output = _run(args)
    assert code != 0
    assert "production profile" in output


def test_refuses_a_profile_that_does_not_exactly_match_expected(tmp_path: Path):
    az = _fake_az(tmp_path)
    args = _base_args(tmp_path / "out", az)
    args[args.index("-ExpectedTestProfile") + 1] = "Kestrel-Test-Other"
    code, output = _run(args)
    assert code != 0
    assert "does not exactly match" in output


def test_refuses_an_empty_profile(tmp_path: Path):
    az = _fake_az(tmp_path)
    args = _base_args(tmp_path / "out", az)
    args[args.index("-Profile") + 1] = " "
    code, output = _run(args)
    assert code != 0
    assert "-Profile is empty" in output


def test_refuses_an_empty_expected_profile(tmp_path: Path):
    az = _fake_az(tmp_path)
    args = _base_args(tmp_path / "out", az)
    args[args.index("-ExpectedTestProfile") + 1] = " "
    code, output = _run(args)
    assert code != 0
    assert "-ExpectedTestProfile is empty" in output


def test_refuses_an_empty_production_profile(tmp_path: Path):
    az = _fake_az(tmp_path)
    args = _base_args(tmp_path / "out", az)
    args[args.index("-ProductionProfile") + 1] = " "
    code, output = _run(args)
    assert code != 0
    assert "-ProductionProfile is empty" in output


def test_without_spend_signatures_nothing_is_called(tmp_path: Path):
    az_marker = tmp_path / "az-called.txt"
    signtool_marker = tmp_path / "signtool-called.txt"
    az = _fake_az(tmp_path, record=az_marker, exit_code=1)
    _fake_signtool(tmp_path, signtool_marker)
    code, output = _run(_base_args(tmp_path / "out", az))
    assert code == 0, output
    assert "endpoint: https://example.invalid" in output
    assert "account:  Kestrelapp" in output
    assert "profile:  Kestrel-Test" in output
    assert "4" in output and "ConfirmTestProfileType" in output
    assert not az_marker.exists()
    assert not signtool_marker.exists()


def test_spend_requires_confirming_the_test_profile_type(tmp_path: Path):
    az_marker = tmp_path / "az-called.txt"
    az = _fake_az(tmp_path, record=az_marker)
    args = _base_args(tmp_path / "out", az, spend=True)
    args.remove("-ConfirmTestProfileType")
    code, output = _run(args)
    assert code != 0
    assert "ConfirmTestProfileType" in output
    assert not az_marker.exists()


def test_not_logged_in_stops_before_the_kit_or_a_signature(tmp_path: Path):
    signtool_marker = tmp_path / "signtool-called.txt"
    _fake_signtool(tmp_path, signtool_marker)
    az = _fake_az(tmp_path, exit_code=1)
    code, output = _run(_base_args(tmp_path / "out", az, spend=True))
    assert code != 0
    assert "az login" in output
    assert not signtool_marker.exists()
    assert not (tmp_path / "out" / "work" / "kit").exists()


def test_clears_azure_and_identity_environment_variables(tmp_path: Path):
    record = tmp_path / "environment.txt"
    az = _fake_az(tmp_path, record=record, exit_code=1)
    code, output = _run(
        _base_args(tmp_path / "out", az, spend=True),
        env={
            "AZURE_CLIENT_ID": "leaked-client-id",
            "AZURE_TENANT_ID": "leaked-tenant-id",
            "MSI_SECRET": "leaked-msi",
            "IDENTITY_HEADER": "leaked-identity",
            "AZURE_TOKEN_CREDENTIALS": "leaked-token-credentials",
        },
    )
    assert code != 0
    text = record.read_text(encoding="utf-8")
    for name in ("AZURE_CLIENT_ID", "AZURE_TENANT_ID", "MSI_SECRET", "IDENTITY_HEADER"):
        assert f"{name}=[]" in text, name
    assert "AZURE_TOKEN_CREDENTIALS=[]" in text
    assert "leaked" not in text
    assert "az login" in output


def test_refuses_a_service_principal_login(tmp_path: Path):
    signtool_marker = tmp_path / "signtool-called.txt"
    _fake_signtool(tmp_path, signtool_marker)
    az = _fake_az(tmp_path, payload=_SERVICE_PRINCIPAL)
    code, output = _run(_base_args(tmp_path / "out", az, spend=True))
    assert code != 0
    assert "servicePrincipal" in output
    assert "sign in with 'az login' as your own user" in output
    assert not signtool_marker.exists()


def test_the_cap_cannot_be_raised_above_six(tmp_path: Path):
    az = _fake_az(tmp_path)
    args = [*_base_args(tmp_path / "out", az, spend=True), "-Cap", "7"]
    code, output = _run(args)
    assert code != 0
    assert "above the fixed maximum of 6" in output


def test_output_directory_inside_the_repository_is_refused(tmp_path: Path):
    az = _fake_az(tmp_path)
    args = _base_args(DIST / "rehearsal-output", az)
    code, output = _run(args)
    assert code != 0
    assert "inside the repository" in output


def test_unc_output_directory_is_refused(tmp_path: Path):
    az = _fake_az(tmp_path)
    args = _base_args(Path(r"\\server\share\kestrel-rehearsal"), az)
    code, output = _run(args)
    assert code != 0
    assert "UNC path" in output


def test_junction_output_directory_is_refused(tmp_path: Path):
    target = tmp_path / "target"
    target.mkdir()
    junction = tmp_path / "junction"
    created = subprocess.run(  # noqa: S603
        [
            _pwsh(),
            "-NoProfile",
            "-Command",
            f"New-Item -ItemType Junction -Path '{junction}' -Target '{target}' | Out-Null",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert created.returncode == 0, created.stderr
    az = _fake_az(tmp_path)
    code, output = _run(_base_args(junction, az))
    assert code != 0
    assert "junction or reparse point" in output


def test_one_drive_output_directory_is_refused(tmp_path: Path):
    az = _fake_az(tmp_path)
    code, output = _run(_base_args(Path(r"C:\Users\owner\OneDrive\Kestrel"), az))
    assert code != 0
    assert "OneDrive" in output


def test_output_directory_must_be_empty(tmp_path: Path):
    output = tmp_path / "out"
    output.mkdir()
    (output / "old.txt").write_text("stale", encoding="utf-8")
    az = _fake_az(tmp_path)
    code, output_text = _run(_base_args(output, az))
    assert code != 0
    assert "not empty" in output_text


def test_stale_counter_is_refused(tmp_path: Path):
    counter = tmp_path / "signing-calls.txt"
    counter.write_text("old.dll\n", encoding="utf-8")
    harness = tmp_path / "harness.ps1"
    harness.write_text(
        f'. "{SCRIPT}"\n'
        'try { Assert-FreshCounter '
        f'"{counter}"; exit 3 }} catch {{ '
        'Write-Host "CAUGHT: $($_.Exception.Message)"; exit 0 }\n',
        encoding="utf-8",
    )
    done = subprocess.run(  # noqa: S603
        [_pwsh(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(harness)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "already exists" in (done.stdout + done.stderr)


def _signing_harness(tmp_path: Path, body: str) -> tuple[int, str]:
    harness = tmp_path / "harness.ps1"
    harness.write_text(f'. "{SCRIPT}"\n' + body, encoding="utf-8")
    done = subprocess.run(  # noqa: S603
        [_pwsh(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(harness)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return done.returncode, _flatten(done.stdout + done.stderr)


def test_the_cap_stops_the_signing_loop(tmp_path: Path):
    calls = tmp_path / "calls.txt"
    counter = tmp_path / "counter.txt"
    _fake_signtool(tmp_path, calls)
    code, output = _signing_harness(
        tmp_path,
        f'$env:KESTREL_SIGNTOOL = "{tmp_path / "signtool.cmd"}"\n'
        '$env:KESTREL_SIGN_DLIB = "unused.dll"\n'
        '$env:KESTREL_SIGN_META = "unused.json"\n'
        f'$env:KESTREL_SIGN_COUNTER = "{counter}"\n'
        '$env:KESTREL_SIGN_CAP = "2"\n'
        'try { Invoke-SignFiles -Files @("a.dll", "b.dll", "c.dll") }\n'
        'catch { Write-Host "CAUGHT: $($_.Exception.Message)"; exit 0 }\n'
        "exit 3\n",
    )
    assert code == 0, output
    assert "CAUGHT" in output and "budget" in output
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 2
    assert len(counter.read_text(encoding="utf-8").splitlines()) == 2


def test_concurrent_calls_cannot_exceed_the_cap(tmp_path: Path):
    calls = tmp_path / "calls.txt"
    counter = tmp_path / "counter.txt"
    _fake_signtool(tmp_path, calls)
    environment = dict(os.environ)
    environment.update(
        {
            "KESTREL_SIGNTOOL": str(tmp_path / "signtool.cmd"),
            "KESTREL_SIGN_DLIB": "unused.dll",
            "KESTREL_SIGN_META": "unused.json",
            "KESTREL_SIGN_COUNTER": str(counter),
            "KESTREL_SIGN_CAP": "2",
        }
    )
    processes = [
        subprocess.Popen(  # noqa: S603
            [_pwsh(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(SIGN_CALL), f"file{index}.dll"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=environment,
        )
        for index in range(6)
    ]
    for process in processes:
        process.communicate(timeout=120)
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 2


def test_missing_output_fails(tmp_path: Path):
    missing = tmp_path / "missing-installer.exe"
    code, output = _signing_harness(
        tmp_path,
        f'try {{ Assert-OutputsExist @("{missing}"); exit 3 }} '
        'catch { Write-Host "CAUGHT: $($_.Exception.Message)"; exit 0 }\n',
    )
    assert code == 0, output
    assert "missing" in output


def test_metadata_readback_mismatch_fails(tmp_path: Path):
    text = WORKFLOW.read_text(encoding="utf-8")
    tampered = text.replace(
        "CertificateProfileName = $env:SIGN_PROFILE",
        "CertificateProfileName = 'Kestrel'",
    )
    assert tampered != text
    workflow = tmp_path / "release.yml"
    workflow.write_text(tampered, encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    code, output = _signing_harness(
        tmp_path,
        f'$env:RUNNER_TEMP = "{work}"\n'
        f'$Workflow = "{workflow}"\n'
        'try { Write-SigningMetadata -ExpectedEndpoint "https://e" '
        '-ExpectedAccount "Kestrelapp" -ExpectedProfile "Kestrel-Test"; exit 3 } '
        'catch { Write-Host "CAUGHT: $($_.Exception.Message)"; exit 0 }\n',
    )
    assert code == 0, output
    assert "metadata readback" in output and "CertificateProfileName" in output


def test_stale_metadata_is_replaced_and_matches_the_inputs(tmp_path: Path):
    work = tmp_path / "work"
    meta_dir = work / "signing-meta"
    meta_dir.mkdir(parents=True)
    (meta_dir / "metadata.json").write_text('{"Endpoint":"stale"}', encoding="utf-8")
    code, output = _signing_harness(
        tmp_path,
        f'$env:RUNNER_TEMP = "{work}"\n'
        'Write-SigningMetadata -ExpectedEndpoint "https://example.invalid" '
        '-ExpectedAccount "Kestrelapp" -ExpectedProfile "Kestrel-Test" | Out-Null\n',
    )
    assert code == 0, output
    written = json.loads((meta_dir / "metadata.json").read_text(encoding="utf-8-sig"))
    assert written["Endpoint"] == "https://example.invalid"
    assert written["CodeSigningAccountName"] == "Kestrelapp"
    assert written["CertificateProfileName"] == "Kestrel-Test"
    assert "stale" not in json.dumps(written)


def test_the_script_extracts_the_workflow_steps_it_runs(tmp_path: Path):
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    expected = jobs["windows-sign-test"]["steps"]
    check = next(
        s["run"]
        for s in expected
        if s.get("name") == "Verify every binary in the signing kit before the login"
    )
    extracted = tmp_path / "extracted.ps1"
    code, output = _signing_harness(
        tmp_path,
        'Set-Content -LiteralPath '
        f'"{extracted}" -NoNewline '
        '(Get-WorkflowStepRun -JobName "windows-sign-test" '
        '-StepName "Verify every binary in the signing kit before the login")\n',
    )
    assert code == 0, output
    got = extracted.read_text(encoding="utf-8").replace("\r\n", "\n").strip()
    assert got == check.replace("\r\n", "\n").strip()


def test_a_duplicated_step_or_wrong_job_fails(tmp_path: Path):
    text = WORKFLOW.read_text(encoding="utf-8")
    step = "      - name: Verify every binary in the signing kit before the login\n"
    assert text.count(step) == 2  # once per signing job
    first = text.index(step)
    second = text.index(step, first + 1)
    duplicated = tmp_path / "release.yml"
    duplicated.write_text(text[:second] + step + text[second:], encoding="utf-8")
    harness = tmp_path / "harness.ps1"
    harness.write_text(
        f'. "{SCRIPT}"\n'
        f'$Workflow = "{duplicated}"\n'
        'try { Get-WorkflowStepRun -JobName "windows-sign-test" '
        '-StepName "Verify every binary in the signing kit before the login" | Out-Null; exit 3 } '
        'catch { Write-Host "CAUGHT: $($_.Exception.Message)"; exit 0 }\n',
        encoding="utf-8",
    )
    done = subprocess.run(  # noqa: S603
        [_pwsh(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(harness)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    output = done.stdout + done.stderr
    assert done.returncode == 0, output
    assert "found 2 time(s)" in output
    code, output = _signing_harness(
        tmp_path,
        'try { Get-WorkflowStepRun -JobName "windows-tools" '
        '-StepName "Verify every binary in the signing kit before the login" | Out-Null; exit 3 } '
        'catch { Write-Host "CAUGHT: $($_.Exception.Message)"; exit 0 }\n',
    )
    assert code == 0, output
    assert "found 0 time(s)" in output


def test_the_workflow_step_sets_the_stop_preference():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "$ErrorActionPreference = 'Stop'" in text
    assert "Get-WorkflowStepRun -JobName $JobName -StepName $StepName" in text
    assert "-KitRoot" not in text and "-SkipKitCheck" not in text


def test_refuses_when_the_user_object_id_cannot_be_read(tmp_path: Path):
    az = _fake_az(tmp_path, object_id_exit=1)
    code, output = _run(_base_args(tmp_path / "out", az, spend=True))
    assert code != 0
    assert "could not read your user object id" in output


def test_the_default_cap_is_four_with_a_hard_maximum_of_six(tmp_path: Path):
    az = _fake_az(tmp_path)
    code, output = _run(_base_args(tmp_path / "out", az))
    assert code == 0, output
    assert "cap 4; hard maximum 6" in output


def test_a_cap_below_four_is_refused(tmp_path: Path):
    az = _fake_az(tmp_path)
    args = [*_base_args(tmp_path / "out", az, spend=True), "-Cap", "3"]
    code, output = _run(args)
    assert code != 0
    assert "too low for the 4 signatures" in output


def test_the_rehearsal_uses_the_test_job_bodies_and_they_match_production():
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    for step in (
        "Verify every binary in the signing kit before the login",
        "Write the signing metadata",
    ):
        production = next(s["run"] for s in jobs["windows-sign"]["steps"] if s.get("name") == step)
        test = next(s["run"] for s in jobs["windows-sign-test"]["steps"] if s.get("name") == step)
        assert production == test, step
    text = SCRIPT.read_text(encoding="utf-8")
    assert '$SignJob = "windows-sign-test"' in text
    assert "-IsccPath" in text
    assert "$env:Path = (Join-Path $kit" not in text


def _powershell51() -> str:
    powershell = shutil.which("powershell")
    assert powershell, "Windows PowerShell 5.1 is required for the wrapper test"
    return powershell


def _shell(shell: str) -> str:
    return _powershell51() if shell == "powershell" else _pwsh()


def _counting_signtool(directory: Path) -> Path:
    return _write_cmd(
        directory / "signtool-count.cmd",
        [
            'for /f %%C in (\'type "%KESTREL_SIGN_COUNTER%" ^| '
            '%SystemRoot%\\System32\\find.exe /c /v ""\') do '
            'echo %%C>>"%KESTREL_CALL_LOG%"',
            "exit /b 0",
        ],
    )


def _wrapper_env(tmp_path: Path, *, cap: int | None = None, copy: Path | None = None):
    signtool = _counting_signtool(tmp_path)
    environment = dict(os.environ)
    environment.update(
        {
            "KESTREL_SIGNTOOL": str(signtool),
            "KESTREL_SIGN_DLIB": "unused.dll",
            "KESTREL_SIGN_META": "unused.json",
            "KESTREL_SIGN_COUNTER": str(tmp_path / "counter.txt"),
            "KESTREL_CALL_LOG": str(tmp_path / "calls.txt"),
        }
    )
    environment.pop("KESTREL_SIGN_CAP", None)
    environment.pop("KESTREL_REHEARSAL_UNINSTALLER_COPY", None)
    if cap is not None:
        environment["KESTREL_SIGN_CAP"] = str(cap)
    if copy is not None:
        environment["KESTREL_REHEARSAL_UNINSTALLER_COPY"] = str(copy)
    return environment


def _run_wrapper(shell: str, file: str, env: dict[str, str]) -> tuple[int, str]:
    done = subprocess.run(  # noqa: S603
        [
            _shell(shell),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(SIGN_CALL),
            file,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )
    return done.returncode, _flatten(done.stdout + done.stderr)


@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
def test_the_real_wrapper_counts_before_it_signs_under_each_shell(tmp_path: Path, shell: str):
    env = _wrapper_env(tmp_path)
    code, output = _run_wrapper(shell, "a.dll", env)
    assert code == 0, output
    assert (tmp_path / "counter.txt").read_text(encoding="utf-8").splitlines() == ["a.dll"]
    assert (tmp_path / "calls.txt").read_text(encoding="utf-8").splitlines() == ["1"]


@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
def test_the_real_wrapper_stops_at_the_cap_under_each_shell(tmp_path: Path, shell: str):
    env = _wrapper_env(tmp_path, cap=2)
    first_code, _ = _run_wrapper(shell, "a.dll", env)
    second_code, _ = _run_wrapper(shell, "b.dll", env)
    third_code, third_output = _run_wrapper(shell, "c.dll", env)
    assert first_code == 0 and second_code == 0
    assert third_code != 0
    assert "budget of 2 call(s)" in third_output
    assert (tmp_path / "calls.txt").read_text(encoding="utf-8").splitlines() == ["1", "2"]
    assert (tmp_path / "counter.txt").read_text(encoding="utf-8").splitlines() == ["a.dll", "b.dll"]


@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
def test_the_real_wrapper_without_rehearsal_variables_is_unchanged(tmp_path: Path, shell: str):
    env = _wrapper_env(tmp_path)
    code, output = _run_wrapper(shell, "plain.dll", env)
    assert code == 0, output
    assert (tmp_path / "counter.txt").read_text(encoding="utf-8").splitlines() == ["plain.dll"]
    assert (tmp_path / "calls.txt").read_text(encoding="utf-8").splitlines() == ["1"]


@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
def test_the_real_wrapper_copies_the_inno_uninstaller_temp_file(tmp_path: Path, shell: str):
    source = tmp_path / "uninst.e32.tmp"
    source.write_text("signed uninstaller bytes", encoding="utf-8")
    target = tmp_path / "uninstaller.exe"
    code, output = _run_wrapper(shell, str(source), _wrapper_env(tmp_path, copy=target))
    assert code == 0, output
    assert target.read_text(encoding="utf-8") == "signed uninstaller bytes"


@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
def test_the_real_wrapper_does_not_copy_a_non_temp_uninstaller_name(tmp_path: Path, shell: str):
    source = tmp_path / "unins000.exe"
    source.write_text("not the Inno temp name", encoding="utf-8")
    target = tmp_path / "uninstaller.exe"
    code, output = _run_wrapper(shell, str(source), _wrapper_env(tmp_path, copy=target))
    assert code == 0, output
    assert not target.exists()


def test_the_wrapper_uses_no_windows_powershell_5_1_incompatible_apis():
    text = SIGN_CALL.read_text(encoding="utf-8")
    assert "[Convert]::ToHexString(" not in text
    assert "HashData(" not in text
    assert "[Security.Cryptography.SHA256]::Create()" in text
    assert "& powershell.exe" not in text  # the caller names the shell


def test_metadata_only_writes_the_account_argument_not_the_az_object(tmp_path: Path):
    """Regression for the real run: PowerShell names are case-insensitive, so a local
    `$account = az ... | ConvertFrom-Json` overwrote the `$Account` parameter and the metadata
    got the az object. This runs the real script and reads the metadata file back."""
    az = _fake_az(tmp_path)
    args = [*_base_args(tmp_path / "out", az), "-MetadataOnly"]
    code, output = _run(args)
    assert code == 0, output
    meta = tmp_path / "out" / "work" / "signing-meta" / "metadata.json"
    assert meta.exists()
    written = json.loads(meta.read_text(encoding="utf-8-sig"))
    assert written["CodeSigningAccountName"] == "Kestrelapp"
    assert written["CertificateProfileName"] == "Kestrel-Test"
    assert written["Endpoint"] == "https://example.invalid"
    assert "Metadata-only check passed" in output


def test_metadata_only_spends_no_signature(tmp_path: Path):
    calls = tmp_path / "calls.txt"
    _fake_signtool(tmp_path, calls)
    az = _fake_az(tmp_path)
    code, output = _run([*_base_args(tmp_path / "out", az), "-MetadataOnly"])
    assert code == 0, output
    assert not calls.exists()


def test_refuses_an_account_that_is_an_az_object(tmp_path: Path):
    az = _fake_az(tmp_path)
    args = [*_base_args(tmp_path / "out", az, spend=True)]
    args[args.index("-Account") + 1] = "@{environmentName=AzureCloud; name=Kestrelapp}"
    code, output = _run(args)
    assert code != 0
    assert "plain Artifact Signing account name" in output


def test_metadata_readback_rejects_a_wrong_account(tmp_path: Path):
    text = WORKFLOW.read_text(encoding="utf-8")
    tampered = text.replace(
        "CodeSigningAccountName = $env:SIGN_ACCOUNT",
        "CodeSigningAccountName = 'Kestrel'",
    )
    assert tampered != text
    workflow = tmp_path / "release.yml"
    workflow.write_text(tampered, encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    code, output = _signing_harness(
        tmp_path,
        f'$env:RUNNER_TEMP = "{work}"\n'
        f'$Workflow = "{workflow}"\n'
        'try { Write-SigningMetadata -ExpectedEndpoint "https://e" '
        '-ExpectedAccount "Kestrelapp" -ExpectedProfile "Kestrel-Test"; exit 3 } '
        'catch { Write-Host "CAUGHT: $($_.Exception.Message)"; exit 0 }\n',
    )
    assert code == 0, output
    assert "CodeSigningAccountName" in output and "expected 'Kestrelapp'" in output


def test_the_project_python_is_resolved_from_dot_venv(tmp_path: Path):
    work = tmp_path / "repo"
    (work / ".venv" / "Scripts").mkdir(parents=True)
    (work / ".venv" / "Scripts" / "python.exe").write_text("", encoding="utf-8")
    code, output = _signing_harness(
        tmp_path,
        f'$Repo = "{work}"\n'
        '$resolved = Resolve-RehearsalPython ""\n'
        'Write-Host "resolved=$resolved"\n',
    )
    assert code == 0, output
    assert str(work / ".venv" / "Scripts" / "python.exe") in output


def test_a_missing_project_python_names_the_python_switch(tmp_path: Path):
    work = tmp_path / "repo"
    work.mkdir()
    code, output = _signing_harness(
        tmp_path,
        f'$Repo = "{work}"\n'
        'try { Resolve-RehearsalPython "" | Out-Null; exit 3 } '
        'catch { Write-Host "CAUGHT: $($_.Exception.Message)"; exit 0 }\n',
    )
    assert code == 0, output
    assert "no project environment" in output and "-Python" in output


def test_no_script_reassigns_a_parameter_name():
    """PowerShell names are case-insensitive; a local $account overwrote $Account in the real
    run. No script may assign a name equal to one of its own parameters."""
    for path in (SCRIPT, SIGN_CALL, ROOT / "packaging" / "build_windows.ps1"):
        text = path.read_text(encoding="utf-8")
        block = text.split("param(", 1)[1].split("\n)", 1)[0]
        parameters = {
            name.lower() for name in re.findall(r"\[(?:string|int|switch)\]\$(\w+)", block)
        }
        body = text.split("\n)", 1)[1]
        assigned = {
            name.lower() for name in re.findall(r"(?m)^\s*\$(\w+)\s*=", body)
        }
        assert parameters.isdisjoint(assigned), (path.name, parameters & assigned)


def test_the_post_check_passes_test_mode_outputs_with_a_non_empty_publisher(tmp_path: Path):
    files = []
    for index in range(4):
        path = tmp_path / f"output{index}.exe"
        path.write_bytes(b"fake signed output")
        files.append(str(path))
    listed = ", ".join(f'"{path}"' for path in files)
    code, output = _signing_harness(
        tmp_path,
        'function New-TestCertificate([string] $Subject) {\n'
        '  $rsa = [System.Security.Cryptography.RSA]::Create(2048)\n'
        '  $request = [System.Security.Cryptography.X509Certificates.CertificateRequest]::new(\n'
        '    $Subject, $rsa, [System.Security.Cryptography.HashAlgorithmName]::SHA256,\n'
        '    [System.Security.Cryptography.RsaSignaturePadding]::Pkcs1)\n'
        '  $now = [DateTimeOffset]::UtcNow\n'
        '  return $request.CreateSelfSigned($now.AddDays(-1), $now.AddDays(1))\n'
        '}\n'
        "$script:cert = New-TestCertificate 'CN=Test Signer (TEST ONLY), O=Test, C=US'\n"
        "$script:stamp = New-TestCertificate 'CN=Test Timestamp, O=Test, C=US'\n"
        'function Get-AuthenticodeSignature {\n'
        '  param([string] $FilePath)\n'
        '  return [pscustomobject]@{ Status = "UnknownError"; '
        'SignerCertificate = $script:cert; TimeStamperCertificate = $script:stamp }\n'
        '}\n'
        f'Test-RehearsalOutputs -Files @({listed}) -Publisher "Kestrel-Test"\n'
        'Write-Host "post-check ok"\n',
    )
    assert code == 0, output
    assert "post-check ok" in output


def test_an_empty_publisher_is_the_shared_rules_binding_error(tmp_path: Path):
    file = tmp_path / "output.exe"
    file.write_bytes(b"fake")
    code, output = _signing_harness(
        tmp_path,
        f'. "{ROOT / "packaging" / "signature_check.ps1"}"\n'
        'try { Get-KestrelSignatureProblem -Path '
        f'"{file}" -Mode test -Publisher ""; exit 3 }} '
        'catch { Write-Host "CAUGHT: $($_.Exception.Message)"; exit 0 }\n',
    )
    assert code == 0, output
    assert "Cannot bind argument to parameter 'Publisher'" in output


def test_the_rehearsal_passes_a_non_empty_publisher_to_the_post_check():
    text = SCRIPT.read_text(encoding="utf-8")
    assert '[string]$Publisher = "rehearsal-test-profile"' in text
    assert "Test-RehearsalOutputs -Files $expected -Publisher $RehearsalPublisher" in text
    assert '-Publisher ""' not in text


def test_the_counting_signtool_counts_with_windows_find_whatever_the_path_holds(tmp_path):
    """Git Bash puts its own find first on PATH; the fake signtool must still use Windows' find,
    or the count is wrong and the wrapper test can walk the whole drive (D-TEST-2075)."""
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    _write_cmd(decoy / "find.bat", ["echo invented-decoy-find", "exit /b 3"])
    signtool = _counting_signtool(tmp_path)
    counter = tmp_path / "counter.txt"
    counter.write_text("one\ntwo\n", encoding="utf-8")
    calls = tmp_path / "calls.txt"
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join([str(decoy), env.get("PATH", "")])
    env["KESTREL_SIGN_COUNTER"] = str(counter)
    env["KESTREL_CALL_LOG"] = str(calls)
    done = subprocess.run(  # noqa: S603
        ["cmd.exe", "/d", "/c", str(signtool)],
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=60, check=False,
    )
    assert done.returncode == 0
    assert calls.read_text(encoding="utf-8").split() == ["2"]
