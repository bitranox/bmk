#Requires -Version 5.1
<#
.SYNOPSIS
    bmk's Windows agent: map the share, then run the test suite or build an executable.

.DESCRIPTION
    bmk copies this script to the Windows host under a per-run name and runs it with
    `powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File <name>.ps1`.
    Nothing reaches it on the command line: it reads two lines from stdin, the share
    password first and then the request (base64 of UTF-8 JSON, see bmk's
    adapters/stagerunner/windows/gate.py AgentRequest). The password never touches argv,
    a file or a log.

    The request's `mode` picks the job. `test`: the project is read straight from the
    mapped share and nothing is written into it:
    the venv lives under %LOCALAPPDATA%\bmk\venvs (kept between runs; a run of the same
    checkout started while another is active takes its own <name>.N slot); the bytecode
    cache and hypothesis's storage directory sit beside the venv and are kept with it;
    everything else a run writes (coverage data) goes to a per-run directory under
    %LOCALAPPDATA%\bmk\runs, which is deleted at the end; run directories older than
    24 hours are swept at the start. `build`: the staged source bmk wrote below the
    project's git directory is copied into the run directory, compiled there with Nuitka and
    MSVC, the executable is run once with --version and copied to the request's output
    directory on the share; with a `folder` in the request the build is a folder instead,
    packed as one zip before its program runs, once, from an unpacked copy, and the zip is
    copied. A result of stage `copy` with rc 0 is success.

    Output: uv's and pytest's lines are streamed as they come, then exactly one line
    `BMK-WINDOWS-RESULT <base64 of UTF-8 JSON>` carrying {stage, rc, detail}. The result
    is base64 because the remote console re-encodes text (cp850), and the marker line is
    the only one bmk parses.
#>
[CmdletBinding()]
param()

Set-StrictMode -Version 3.0
$ErrorActionPreference = 'Stop'

$script:ResultMarker = 'BMK-WINDOWS-RESULT '
$script:SweepHours = 24
$script:MaxVenvSlots = 32
# ERROR_ALREADY_ASSIGNED: the drive letter is mapped already in this logon session.
$script:AlreadyAssigned = 85

try {
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
} catch {
    # No console attached: the default encoding stays; only non-ASCII output suffers.
    $null = $_
}

Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class BmkWNet {
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    public class NETRESOURCE {
        public int dwScope; public int dwType = 1; public int dwDisplayType; public int dwUsage;
        public string lpLocalName; public string lpRemoteName; public string lpComment; public string lpProvider;
    }
    [DllImport("mpr.dll", CharSet = CharSet.Unicode)]
    public static extern int WNetAddConnection2(NETRESOURCE nr, string password, string user, int flags);
    [DllImport("mpr.dll", CharSet = CharSet.Unicode)]
    public static extern int WNetCancelConnection2(string name, int flags, bool force);
}
'@

function Write-AgentResult {
    param([string]$Stage, [int]$Rc, [string]$Detail)
    $payload = [ordered]@{ stage = $Stage; rc = $Rc; detail = $Detail } | ConvertTo-Json -Compress
    $encoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($payload))
    [Console]::Out.WriteLine($script:ResultMarker + $encoded)
}

function Read-AgentRequest {
    $encoded = [Console]::In.ReadLine()
    if ([string]::IsNullOrWhiteSpace($encoded)) {
        throw 'no request line on stdin'
    }
    $json = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($encoded.Trim()))
    return $json | ConvertFrom-Json
}

function Connect-Share {
    param([string]$Drive, [string]$Unc, [string]$User, [string]$Secret)
    $resource = New-Object BmkWNet+NETRESOURCE
    $resource.lpLocalName = $Drive
    $resource.lpRemoteName = $Unc
    $rc = [BmkWNet]::WNetAddConnection2($resource, $Secret, $User, 0)
    if ($rc -eq $script:AlreadyAssigned) {
        $null = [BmkWNet]::WNetCancelConnection2($Drive, 0, $true)
        $rc = [BmkWNet]::WNetAddConnection2($resource, $Secret, $User, 0)
    }
    return $rc
}

function Enter-VenvSlot {
    # Runs of one checkout (make test-windows twice, or make push beside make test) must not share
    # a venv: one run's FRESH removal or sync would pull packages out from under the other's
    # pytest. Each run takes the first FREE slot - <name>, then <name>.1, <name>.2 - and never
    # waits, so sequential runs keep reusing the warm <name> venv. A slot is taken by holding its
    # <venv>.lock open with no sharing; the OS closes it when this process ends, however it ends,
    # so a killed run frees its slot. The file sits BESIDE the venv because FRESH deletes the venv.
    param([string]$VenvRoot, [string]$Name)
    $null = New-Item -ItemType Directory -Force -Path $VenvRoot
    for ($slot = 0; $slot -lt $script:MaxVenvSlots; $slot++) {
        $venv = Join-Path $VenvRoot $(if ($slot -eq 0) { $Name } else { "$Name.$slot" })
        try {
            $held = [IO.File]::Open($venv + '.lock', [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
        } catch [System.IO.IOException] {
            continue
        }
        if ($slot -gt 0) {
            [Console]::Out.WriteLine("bmk-windows: other runs of this checkout are active; using venv $venv")
        }
        return [pscustomobject]@{ Venv = $venv; Held = $held }
    }
    throw "all $($script:MaxVenvSlots) venv slots of $Name under $VenvRoot are in use"
}

function Invoke-StaleRunSweep {
    param([string]$RunRoot)
    $cutoff = (Get-Date).AddHours(-$script:SweepHours)
    Get-ChildItem -LiteralPath $RunRoot -Directory -ErrorAction SilentlyContinue |
        Where-Object { $_.LastWriteTime -lt $cutoff } |
        ForEach-Object { Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction SilentlyContinue }
}

function Invoke-Streamed {
    # Run a native command, stream every line, return its exit code. 'Continue' because under
    # 'Stop' a native command writing to stderr becomes a terminating error in PowerShell 5.1.
    param([string]$FilePath, [string[]]$ArgumentList)
    $ErrorActionPreference = 'Continue'
    # A command that cannot be started never sets LASTEXITCODE, so it would report the previous
    # command's code; 9009 is cmd's "not recognized".
    if (-not (Get-Command -Name $FilePath -ErrorAction SilentlyContinue)) {
        [Console]::Out.WriteLine("bmk-windows: $FilePath not found")
        return 9009
    }
    & $FilePath @ArgumentList 2>&1 | ForEach-Object { [Console]::Out.WriteLine("$_") }
    return $LASTEXITCODE
}

function Initialize-RunEnvironment {
    # Bytecode goes to $PycDir, never beside the source on the share, and IS written: a suite that
    # starts Python children (a CLI run as python -m pkg) otherwise compiles every import in every
    # child. Measured on the Windows host: 3.2 s per start against 1.6 s with .pyc, and under load
    # one project's children ran past their own timeouts. Python checks each .pyc against its
    # source's mtime and size, so a cache kept between runs never serves stale code.
    # hypothesis keeps its unicode tables and constants cache in its storage directory and builds
    # them on the first draw of a process that finds none: about 1 s cold against 0.05 s warm,
    # measured. In a fresh directory per run that one draw lands in whichever test draws first in
    # each pytest worker and trips its too_slow health check, a different test each run; a
    # directory kept between runs pays the build once.
    param([string]$RunDir, [string]$PycDir, [string]$HypothesisDir)
    $env:PYTHONPYCACHEPREFIX = $PycDir
    $env:PYTHONIOENCODING = 'utf-8'
    $env:PYTHONUTF8 = '1'
    $env:COVERAGE_FILE = Join-Path $RunDir '.coverage'
    $env:HYPOTHESIS_STORAGE_DIRECTORY = $HypothesisDir
    $env:UV_NO_PROGRESS = '1'
    # git refuses a repository on a share owned by another user ("dubious ownership"); trust
    # it for this run's processes only, never in a global git config.
    $env:GIT_CONFIG_COUNT = '1'
    $env:GIT_CONFIG_KEY_0 = 'safe.directory'
    $env:GIT_CONFIG_VALUE_0 = '*'
}

function Invoke-Gate {
    param($Request, [string]$RunDir)
    if ($Request.source_archive) {
        return Invoke-CopiedGate -Request $Request -RunDir $RunDir
    }
    $projectDir = $Request.drive + '\' + $Request.project_rel
    if (-not (Test-Path -LiteralPath (Join-Path $projectDir 'pyproject.toml'))) {
        return @{ stage = 'setup'; rc = 1; detail = "no pyproject.toml at $projectDir on the mapped share" }
    }
    $slot = Enter-VenvSlot -VenvRoot (Join-Path $env:LOCALAPPDATA 'bmk\venvs') -Name $Request.venv_name
    try {
        return Invoke-VenvGate -Request $Request -RunDir $RunDir -ProjectDir $projectDir -Venv $slot.Venv
    } finally {
        $slot.Held.Dispose()
    }
}

function Get-SessionProcessId {
    # The sshd process this agent's ssh session runs under, or 0 outside ssh.
    $current = $PID
    for ($step = 0; $step -lt 6; $step++) {
        $process = Get-CimInstance Win32_Process -Filter "ProcessId=$current"
        if (-not $process) { return 0 }
        if ($process.Name -like 'sshd*') { return [int]$process.ProcessId }
        $current = $process.ParentProcessId
    }
    return 0
}

function Invoke-SessionWatch {
    # Windows does not end a session's programs when its ssh connection goes away, so a run stopped
    # on the calling side would keep its test workers here. A second runspace waits for the
    # session's sshd to end, then ends whatever this agent has started, again and again until the
    # agent, whose current step fails with it, has cleaned up and left.
    param([int]$SessionId, [int]$AgentId)
    if ($SessionId -eq 0) { return $null }
    $watch = [PowerShell]::Create()
    $null = $watch.AddScript({
        param($SessionId, $AgentId)
        while (Get-Process -Id $SessionId -ErrorAction SilentlyContinue) { Start-Sleep -Seconds 2 }
        while ($true) {
            Get-CimInstance Win32_Process -Filter "ParentProcessId=$AgentId" |
                Where-Object { $_.Name -ne 'conhost.exe' } |
                ForEach-Object { & "$env:SystemRoot\System32\taskkill.exe" /T /F /PID $_.ProcessId 2>&1 | Out-Null }
            Start-Sleep -Milliseconds 500
        }
    }).AddArgument($SessionId).AddArgument($AgentId)
    $null = $watch.BeginInvoke()
    return $watch
}

function Test-NeedsShare {
    # A test run whose project came as an archive reads nothing from the share, so a machine that
    # cannot map it can still test. A build always reads and writes there.
    param($Request)
    return -not ($Request.mode -eq 'test' -and $Request.source_archive)
}

function Expand-Source {
    # Unpack the project bmk sent into $Destination, replacing what a killed run left there. The path
    # is the same for every run of a venv slot, so the venv's editable install and the bytecode cache
    # beside it stay valid. System32's tar by its full path: another tar on PATH (Cygwin, Git) reads
    # the drive letter of a path as a remote host.
    param([string]$Archive, [string]$Destination)
    if (Test-Path -LiteralPath $Destination) {
        Remove-Item -LiteralPath $Destination -Recurse -Force
    }
    $null = New-Item -ItemType Directory -Force -Path $Destination
    return Invoke-Streamed -FilePath (Join-Path $env:SystemRoot 'System32\tar.exe') -ArgumentList @('-xf', $Archive, '-C', $Destination)
}

function Invoke-CopiedSourceRemoval {
    # A program that was just ended can hold a file for a moment longer, so try for a few seconds.
    param([string]$Path)
    for ($try = 0; $try -lt 20 -and (Test-Path -LiteralPath $Path); $try++) {
        Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction SilentlyContinue
        if (Test-Path -LiteralPath $Path) { Start-Sleep -Milliseconds 500 }
    }
}

function Invoke-StaleSourceSweep {
    # What a machine that lost power mid-run left behind: it can hold a project's .env.
    param([string]$VenvRoot)
    $limit = (Get-Date).AddDays(-1)
    $found = @(Get-ChildItem -LiteralPath $PSScriptRoot -File -Filter 'bmk-windows-source-*.tar.gz' -ErrorAction SilentlyContinue)
    if (Test-Path -LiteralPath $VenvRoot) {
        $found += @(Get-ChildItem -LiteralPath $VenvRoot -Directory -Filter '*.src')
    }
    $found | Where-Object { $_.LastWriteTime -lt $limit } |
        ForEach-Object { Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction SilentlyContinue }
}

function Invoke-CopiedGate {
    # The run of a machine that reads the share too slowly: the project comes as an archive.
    param($Request, [string]$RunDir)
    $archive = Join-Path $PSScriptRoot $Request.source_archive
    $slot = Enter-VenvSlot -VenvRoot (Join-Path $env:LOCALAPPDATA 'bmk\venvs') -Name $Request.venv_name
    $source = $slot.Venv + '.src'
    try {
        $rc = Expand-Source -Archive $archive -Destination $source
        Remove-Item -LiteralPath $archive -Force
        if ($rc -ne 0) {
            return @{ stage = 'setup'; rc = $rc; detail = "unpacking the project's copy failed" }
        }
        return Invoke-VenvGate -Request $Request -RunDir $RunDir -ProjectDir $source -Venv $slot.Venv
    } finally {
        # The copy can hold the project's .env, so it never outlives the run.
        Set-Location -LiteralPath $env:LOCALAPPDATA
        Invoke-CopiedSourceRemoval -Path $source
        $slot.Held.Dispose()
    }
}

function Invoke-VenvGate {
    # Everything that reads or writes the run's venv; the caller holds its slot throughout.
    # PowerShell variable names ignore case: $projectDir and $venv below ARE these parameters.
    param($Request, [string]$RunDir, [string]$ProjectDir, [string]$Venv)
    # The bytecode cache and hypothesis's storage sit beside the venv, so they belong to the slot
    # this run holds and stay warm for the next run of the checkout; FRESH removes them with the venv.
    $pycDir = $venv + '.pyc'
    $hypothesisDir = $venv + '.hypothesis'
    if ($Request.fresh) {
        foreach ($stale in @($venv, $pycDir, $hypothesisDir)) {
            if (Test-Path -LiteralPath $stale) {
                [Console]::Out.WriteLine("bmk-windows: FRESH - removing $stale")
                Remove-Item -LiteralPath $stale -Recurse -Force
            }
        }
    }
    Initialize-RunEnvironment -RunDir $RunDir -PycDir $pycDir -HypothesisDir $hypothesisDir
    Set-Location -LiteralPath $projectDir

    # UV_PROJECT_ENVIRONMENT is for the sync alone: left set for pytest, every uv call a test
    # makes on a scratch project would sync THIS venv, and an --exact sync strips it mid-run.
    [Console]::Out.WriteLine("bmk-windows: uv $($Request.sync_args -join ' ')")
    $env:UV_PROJECT_ENVIRONMENT = $venv
    $rc = Invoke-Streamed -FilePath 'uv' -ArgumentList @($Request.sync_args)
    Remove-Item -LiteralPath 'Env:UV_PROJECT_ENVIRONMENT' -ErrorAction SilentlyContinue
    if ($rc -ne 0) {
        return @{ stage = 'sync'; rc = $rc; detail = "uv sync failed in $projectDir" }
    }

    # The tests see the venv as make test's pytest does: VIRTUAL_ENV and pip-audit pinned at it,
    # and its Scripts first on PATH so a test running a console script (ruff, pip-audit) gets
    # the one installed for this interpreter.
    $python = Join-Path $venv 'Scripts\python.exe'
    $env:VIRTUAL_ENV = $venv
    $env:PIPAPI_PYTHON_LOCATION = $python
    $env:PATH = (Join-Path $venv 'Scripts') + [IO.Path]::PathSeparator + $env:PATH
    $pytestArgs = @('-m', 'pytest', '-p', 'no:cacheprovider') + @($Request.pytest_args)
    [Console]::Out.WriteLine("bmk-windows: python $($pytestArgs -join ' ')")
    $rc = Invoke-Streamed -FilePath $python -ArgumentList $pytestArgs
    return @{ stage = 'pytest'; rc = $rc; detail = '' }
}

function Invoke-Build {
    # An executable build: copy the staged source off the share, compile it with Nuitka and MSVC
    # in this run's local directory, smoke-test it, and copy the result back to the share: the
    # executable, or a zip of the folder it lies in when the request names one.
    param($Request, [string]$RunDir)
    $source = $Request.drive + '\' + $Request.source_rel
    $out = $Request.drive + '\' + $Request.out_rel
    if (-not (Test-Path -LiteralPath (Join-Path $source 'pyproject.toml'))) {
        return @{ stage = 'setup'; rc = 1; detail = "no pyproject.toml at $source on the mapped share" }
    }
    Initialize-RunEnvironment -RunDir $RunDir -PycDir (Join-Path $RunDir 'pyc') -HypothesisDir (Join-Path $RunDir 'hypothesis')
    $src = Join-Path $RunDir 'src'
    Copy-Item -LiteralPath $source -Destination $src -Recurse -Force
    Set-Location -LiteralPath $src

    $rc = Invoke-Streamed -FilePath 'uv' -ArgumentList @('python', 'install', $Request.python)
    if ($rc -ne 0) {
        return @{ stage = 'python'; rc = $rc; detail = "uv python install $($Request.python) failed" }
    }
    # install keeps an installed release candidate; upgrade moves it to the newest patch. Best
    # effort, like bmk's own venv provisioning: offline it fails and the installed one is used.
    $rc = Invoke-Streamed -FilePath 'uv' -ArgumentList @('python', 'upgrade', $Request.python)
    if ($rc -ne 0) {
        [Console]::Out.WriteLine("bmk-windows: uv python upgrade $($Request.python) failed (exit $rc); building on the installed one")
    }

    $venv = Join-Path $RunDir 'venv'
    if (Test-Path -LiteralPath (Join-Path $src 'uv.lock')) {
        $env:UV_PROJECT_ENVIRONMENT = $venv
        $rc = Invoke-Streamed -FilePath 'uv' -ArgumentList @('sync', '--frozen', '--no-dev', '--no-editable', '--python', $Request.python)
        Remove-Item -LiteralPath 'Env:UV_PROJECT_ENVIRONMENT' -ErrorAction SilentlyContinue
    } else {
        $rc = Invoke-Streamed -FilePath 'uv' -ArgumentList @('venv', '--python', $Request.python, $venv)
        if ($rc -eq 0) {
            $rc = Invoke-Streamed -FilePath 'uv' -ArgumentList @('pip', 'install', '--python', (Join-Path $venv 'Scripts\python.exe'), $src)
        }
    }
    if ($rc -ne 0) {
        return @{ stage = 'sync'; rc = $rc; detail = "installing the project into the build venv failed" }
    }
    $python = Join-Path $venv 'Scripts\python.exe'
    # bmk picks the Nuitka version, not the project, so the project's uv cooldown (exclude-newer)
    # must not veto it; zstandard and ordered-set still resolve inside the project's window.
    $rc = Invoke-Streamed -FilePath 'uv' -ArgumentList @('pip', 'install', '--python', $python, '--exclude-newer-package', 'nuitka=false', $Request.nuitka_requirement, 'zstandard', 'ordered-set')
    if ($rc -ne 0) {
        return @{ stage = 'sync'; rc = $rc; detail = "installing $($Request.nuitka_requirement) failed" }
    }

    $module, $function = $Request.entry_point.Split(':')
    $launcher = Join-Path $RunDir 'launcher.py'
    $code = "import sys`nfrom $module import $function`nsys.exit($function())`n"
    [IO.File]::WriteAllText($launcher, $code, (New-Object System.Text.UTF8Encoding $false))
    $exeName = $Request.name + '.exe'
    $buildDir = Join-Path $RunDir 'build'
    $mode = 'onefile'
    $exeDir = $buildDir
    if ($Request.folder) {
        $mode = 'standalone'
        # Nuitka names its folder after the script it compiled, launcher.py.
        $exeDir = Join-Path $buildDir 'launcher.dist'
    }
    $nuitkaArgs = @('-m', 'nuitka', "--mode=$mode", '--msvc=latest', '--assume-yes-for-downloads', "--output-dir=$buildDir", "--output-filename=$exeName") + @($Request.nuitka_args) + @($launcher)
    $rc = Invoke-Streamed -FilePath $python -ArgumentList $nuitkaArgs
    $exe = Join-Path $exeDir $exeName
    if ($rc -ne 0) {
        return @{ stage = 'build'; rc = $rc; detail = "nuitka exited $rc" }
    }
    if (-not (Test-Path -LiteralPath $exe)) {
        return @{ stage = 'build'; rc = 1; detail = "nuitka wrote no $exe" }
    }
    $result = $exe
    if (-not $Request.folder) {
        $rc = Invoke-Streamed -FilePath $exe -ArgumentList @('--version')
        if ($rc -ne 0) {
            return @{ stage = 'smoke'; rc = $rc; detail = "$exeName --version exited $rc" }
        }
    } else {
        $result = Join-Path $RunDir ($Request.name + '.zip')
        $packDir = Join-Path $RunDir 'pack'
        $folder = Join-Path $packDir $Request.folder
        try {
            $null = New-Item -ItemType Directory -Force -Path $packDir
            # Copied, not renamed: a virus scanner can still hold a file that was just
            # written, which blocks a rename of its folder but not a read.
            Copy-Item -LiteralPath $exeDir -Destination $folder -Recurse
        } catch {
            return @{ stage = 'build'; rc = 1; detail = "copying the built folder to $folder failed: $($_.Exception.Message)" }
        }
        # Python's zipfile, not Compress-Archive: the separator that one writes into the names
        # depends on the host's .NET Framework.
        $rc = Invoke-Streamed -FilePath $python -ArgumentList @('-I', '-m', 'zipfile', '-c', $result, $folder)
        if ($rc -ne 0) {
            return @{ stage = 'build'; rc = $rc; detail = "packing $($Request.folder) exited $rc" }
        }
        # The zip is what people get, so its unpacked copy is what has to start, in its own folder.
        # Not the build folder: what a first start writes beside the program would be packed.
        $unpackDir = Join-Path $RunDir 'unpacked'
        $rc = Invoke-Streamed -FilePath $python -ArgumentList @('-I', '-m', 'zipfile', '-e', $result, $unpackDir)
        if ($rc -ne 0) {
            return @{ stage = 'build'; rc = $rc; detail = "unpacking $($Request.name).zip exited $rc" }
        }
        $unpacked = Join-Path $unpackDir $Request.folder
        try {
            Set-Location -LiteralPath $unpacked
            $rc = Invoke-Streamed -FilePath (Join-Path $unpacked $exeName) -ArgumentList @('--version')
        } finally {
            Set-Location -LiteralPath $src
        }
        if ($rc -ne 0) {
            return @{ stage = 'smoke'; rc = $rc; detail = "$exeName --version from the unpacked zip exited $rc" }
        }
    }
    $file = Split-Path -Leaf $result
    try {
        $null = New-Item -ItemType Directory -Force -Path $out
        Copy-Item -LiteralPath $result -Destination (Join-Path $out $file) -Force
    } catch {
        return @{ stage = 'copy'; rc = 1; detail = "copying $file to $out failed: $($_.Exception.Message)" }
    }
    return @{ stage = 'copy'; rc = 0; detail = '' }
}

$runDir = $null
$drive = $null
try {
    $secret = [Console]::In.ReadLine()
    $request = Read-AgentRequest
    $watch = Invoke-SessionWatch -SessionId (Get-SessionProcessId) -AgentId $PID
    $runRoot = Join-Path $env:LOCALAPPDATA 'bmk\runs'
    $null = New-Item -ItemType Directory -Force -Path $runRoot
    Invoke-StaleRunSweep -RunRoot $runRoot
    Invoke-StaleSourceSweep -VenvRoot (Join-Path $env:LOCALAPPDATA 'bmk\venvs')
    $runDir = Join-Path $runRoot $request.run_id
    $null = New-Item -ItemType Directory -Force -Path $runDir

    $needsShare = Test-NeedsShare -Request $request
    $mapRc = 0
    if ($needsShare) {
        $mapRc = Connect-Share -Drive $request.drive -Unc $request.share_unc -User $request.user -Secret $secret
    }
    $secret = $null
    if ($mapRc -ne 0) {
        Write-AgentResult -Stage 'map' -Rc $mapRc -Detail "WNetAddConnection2 $($request.share_unc) as $($request.drive) failed (Win32 error $mapRc)"
    } else {
        if ($needsShare) {
            $drive = $request.drive
        }
        if ($request.mode -eq 'build') {
            $outcome = Invoke-Build -Request $request -RunDir $runDir
        } else {
            $outcome = Invoke-Gate -Request $request -RunDir $runDir
        }
        Write-AgentResult -Stage $outcome.stage -Rc $outcome.rc -Detail $outcome.detail
    }
} catch {
    Write-AgentResult -Stage 'setup' -Rc 1 -Detail ("agent error: " + $_.Exception.Message)
} finally {
    Set-Location -LiteralPath $env:LOCALAPPDATA
    if ($drive) {
        $null = [BmkWNet]::WNetCancelConnection2($drive, 0, $true)
    }
    if ($runDir -and (Test-Path -LiteralPath $runDir)) {
        Remove-Item -LiteralPath $runDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    # The run's archive bears the agent's own run id, so it is found even when the request never was.
    $sent = (Split-Path -Leaf $PSCommandPath) -replace '^bmk-windows-agent-(.+)\.ps1$', 'bmk-windows-source-$1.tar.gz'
    if ($sent -like 'bmk-windows-source-*') {
        Remove-Item -LiteralPath (Join-Path $PSScriptRoot $sent) -Force -ErrorAction SilentlyContinue
    }
    Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue
}
exit 0
