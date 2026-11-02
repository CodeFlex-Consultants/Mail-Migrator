$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

if (-not (Get-Command py -ErrorAction SilentlyContinue)) {
    throw 'Python launcher (py) was not found. Install Python 3.15+ from python.org.'
}

$pyVersion = py -3.15 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>$null
if (-not $pyVersion) {
    $pyVersion = py -3.16 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>$null
}
if (-not $pyVersion) {
    $pyVersion = py -3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>$null
}
if (-not $pyVersion) {
    throw 'Could not determine Python version via py launcher.'
}
$major, $minor = $pyVersion.Split('.')
if (-not ($major -eq 3 -and $minor -ge 15)) {
    throw "Python 3.15+ is required but found $pyVersion. Install Python 3.15+ from python.org."
}

$virtualEnvironment = Join-Path $PSScriptRoot '.venv'
$python = Join-Path $virtualEnvironment 'Scripts\python.exe'
$requirements = Join-Path $PSScriptRoot 'requirements.txt'
$dependencyStamp = Join-Path $virtualEnvironment 'requirements.sha256'

if (-not (Test-Path $python)) {
    py -3 -m venv $virtualEnvironment
    if ($LASTEXITCODE -ne 0) { throw 'Could not create Python virtual environment.' }
}

$currentRequirementsHash = (Get-FileHash -Path $requirements -Algorithm SHA256).Hash
$installedRequirementsHash = if (Test-Path $dependencyStamp) {
    (Get-Content -Path $dependencyStamp -Raw).Trim()
} else { '' }

if ($currentRequirementsHash -ne $installedRequirementsHash) {
    & $python -m pip install --disable-pip-version-check -r $requirements
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
    Set-Content -Path $dependencyStamp -Value $currentRequirementsHash -Encoding ASCII
}

& $python -m mail_migrator @args
exit $LASTEXITCODE
