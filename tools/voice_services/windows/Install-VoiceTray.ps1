#requires -Version 5.1
[CmdletBinding()]
param(
    [string] $Destination,
    [string] $WorkerSource,
    [string] $Python = 'python.exe',
    [Alias('Profile')]
    [ValidateSet('CPU', 'CUDA', 'CLOVA', 'Local')]
    [string] $WorkerProfile,
    [string] $Wheelhouse,
    [switch] $UseExistingVenv
)

$ErrorActionPreference = 'Stop'
$roles = @('STT', 'TTS' | Where-Object {
    Test-Path -LiteralPath (Join-Path $PSScriptRoot "RedVoice$_.exe") -PathType Leaf
})
if ($roles.Count -ne 1) {
    throw 'Run the installer from a ZIP extracted into its own role-specific directory.'
}

$role = $roles[0]
$slug = $role.ToLowerInvariant()
$profiles = if ($role -eq 'STT') { 'CPU', 'CUDA' } else { 'CLOVA', 'Local' }
if (-not $WorkerProfile) { $WorkerProfile = $profiles[0] }
if ($profiles -notcontains $WorkerProfile) {
    throw "Valid $role profiles are $($profiles -join ', ')."
}

$files = @("service_${slug}.py", "requirements-${slug}.txt")
if ($WorkerProfile -eq 'Local') { $files += 'requirements-tts-local.txt' }
if (-not $WorkerSource) { $WorkerSource = $PSScriptRoot }
$source = (Get-Item -LiteralPath $WorkerSource).FullName
foreach ($file in $files) {
    if (-not (Test-Path -LiteralPath (Join-Path $source $file) -PathType Leaf)) {
        throw "Missing $file. Supply the matching worker release with -WorkerSource."
    }
}
if ($Wheelhouse) {
    if (-not (Test-Path -LiteralPath $Wheelhouse -PathType Container)) {
        throw 'The wheelhouse directory is missing.'
    }
    $Wheelhouse = (Get-Item -LiteralPath $Wheelhouse).FullName
}

if (-not $Destination) { $Destination = Join-Path $env:LOCALAPPDATA "RedVoice/$role" }
$dest = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Destination)
$venv = Join-Path $dest '.venv'
$venvPython = Join-Path $venv 'Scripts/python.exe'
if ($UseExistingVenv -and -not (Test-Path -LiteralPath $venvPython -PathType Leaf)) {
    throw 'Prepare the venv at <Destination>/.venv before using -UseExistingVenv.'
}
if (-not $UseExistingVenv) {
    $pythonExe = (Get-Command -Name $Python -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
}

[void][IO.Directory]::CreateDirectory($dest)
$lockName = '.install-redvoice.lock'
$lockPath = Join-Path $dest $lockName
$lock = [IO.FileStream]::new($lockPath, [IO.FileMode]::CreateNew, [IO.FileAccess]::ReadWrite,
    [IO.FileShare]::None, 4096, [IO.FileOptions]::DeleteOnClose)
try {
    $exeName = "RedVoice$role.exe"
    $destExe = Join-Path $dest $exeName
    if (Test-Path -LiteralPath $destExe) {
        throw 'This role is already installed. Choose a new directory to install another version.'
    }

    # 설치가 중단되면 같은 역할만 이 경로에서 재시도할 수 있다.
    $markerPath = Join-Path $dest ".install-redvoice-$slug"
    if (-not (Test-Path -LiteralPath $markerPath -PathType Leaf)) {
        $allowed = @($lockName)
        if ($UseExistingVenv) { $allowed += '.venv' }
        if (@(Get-ChildItem -LiteralPath $dest -Force | Where-Object { $_.Name -notin $allowed }).Count) {
            throw 'Choose an empty role-specific destination. -UseExistingVenv also permits a prepared .venv there.'
        }
        [IO.File]::WriteAllText($markerPath, $role)
    }

    if (-not $UseExistingVenv) {
        & $pythonExe -m venv $venv
        if ($LASTEXITCODE -ne 0) { throw "Could not create the $role virtual environment." }
    }
    & $venvPython -c 'import sys; sys.exit(int(sys.prefix == sys.base_prefix))'
    if ($LASTEXITCODE -ne 0) { throw 'The selected Python interpreter is not a virtual environment.' }

    $pipArgs = @('-m', 'pip', '--isolated', '--disable-pip-version-check', '--no-input',
        'install', '--only-binary=:all:')
    if ($Wheelhouse -or $UseExistingVenv) { $pipArgs += '--no-index' }
    if ($Wheelhouse) { $pipArgs += @('--find-links', $Wheelhouse) }
    $manifest = if ($WorkerProfile -eq 'Local') { 'requirements-tts-local.txt' } else { "requirements-${slug}.txt" }
    $pipArgs += @('-r', (Join-Path $source $manifest))
    & $venvPython @pipArgs
    if ($LASTEXITCODE -ne 0) {
        throw 'Worker dependencies could not be satisfied by compatible wheels or installed packages. Retry with a complete wheelhouse or a prepared venv.'
    }
    & $venvPython -m pip --isolated --disable-pip-version-check check
    if ($LASTEXITCODE -ne 0) { throw 'The worker virtual environment has conflicting requirements.' }

    foreach ($file in $files) {
        Copy-Item -LiteralPath (Join-Path $source $file) -Destination $dest -Force
    }
    $runbook = "README-${slug}.md"
    if (Test-Path -LiteralPath (Join-Path $source $runbook) -PathType Leaf) {
        Copy-Item -LiteralPath (Join-Path $source $runbook) -Destination $dest -Force
    }
    foreach ($doc in @('WINDOWS.md', 'LICENSE')) {
        if (Test-Path -LiteralPath (Join-Path $PSScriptRoot $doc) -PathType Leaf) {
            Copy-Item -LiteralPath (Join-Path $PSScriptRoot $doc) -Destination $dest -Force
        }
    }
    Set-Content -LiteralPath (Join-Path $dest 'voice-profile.txt') -Value $WorkerProfile -Encoding ascii
    $pendingExe = "$destExe.installing"
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $exeName) -Destination $pendingExe -Force
    [IO.File]::Move($pendingExe, $destExe)
    Write-Output $destExe
} finally {
    $lock.Dispose()
}
