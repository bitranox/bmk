# Probe P2: Nuitka onefile build of a CLI on Windows with MSVC.
# Args: -Src <dir holding the extracted project>, -Name <exe name>, -Entry <module:function>, -Work <scratch dir>
param(
    [Parameter(Mandatory)] [string] $Src,
    [Parameter(Mandatory)] [string] $Name,
    [Parameter(Mandatory)] [string] $Entry,
    [Parameter(Mandatory)] [string] $Work
)
# Continue, not Stop: Windows PowerShell 5.1 turns a native tool's stderr line (uv progress) into a
# terminating error under Stop. Every native call checks $LASTEXITCODE instead.
$ErrorActionPreference = 'Continue'
$start = Get-Date
$uv = (Get-Command uv -ErrorAction Stop).Source
"PROBE uv $(& $uv --version)"
& $uv python install 3.15 *> $null
if ($LASTEXITCODE -ne 0) { 'PROBE uv python install failed'; exit 1 }
& $uv python upgrade 3.15 *> $null
$py = (& $uv python find 3.15).Trim()
"PROBE interpreter: $py"
& $py -c "import sys, sysconfig; print('PROBE python', sys.version.split()[0], 'shared', sysconfig.get_config_var('Py_ENABLE_SHARED'))"
$venv = Join-Path $Work 'venv'
& $uv venv -q --python $py $venv
if ($LASTEXITCODE -ne 0) { throw "uv venv failed rc=$LASTEXITCODE" }
$vpy = Join-Path $venv 'Scripts\python.exe'
& $uv pip install -q --python $vpy $Src 'nuitka>=4.4.1' zstandard ordered-set
if ($LASTEXITCODE -ne 0) { throw "uv pip install failed rc=$LASTEXITCODE" }
$module, $func = $Entry.Split(':')
$launcher = Join-Path $Work 'launcher.py'
"import sys`nfrom $module import $func`nsys.exit($func())`n" | Set-Content -Path $launcher -Encoding ascii -NoNewline
"PROBE nuitka $((& $vpy -m nuitka --version | Select-Object -First 1))"
$out = Join-Path $Work 'build'
$log = Join-Path $Work 'nuitka.log'
& $vpy -m nuitka --mode=onefile --msvc=latest --assume-yes-for-downloads "--output-dir=$out" "--output-filename=$Name.exe" $launcher *> $log
$rc = $LASTEXITCODE
if ($rc -ne 0) { "PROBE BUILD FAILED rc=$rc"; Get-Content $log -Tail 40; exit 1 }
"PROBE build seconds {0:N0}" -f ((Get-Date) - $start).TotalSeconds
$exe = Join-Path $out "$Name.exe"
"PROBE size $((Get-Item $exe).Length)"
Select-String -Path $log -Pattern 'MSVC|cl\.exe|compiler' | Select-Object -First 3 | ForEach-Object { 'PROBE log: ' + $_.Line }
& $exe --version
"PROBE smoke rc=$LASTEXITCODE"
"PROBE DONE"
