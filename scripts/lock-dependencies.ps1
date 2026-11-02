#!/usr/bin/env pwsh
# Generate locked dependencies with hashes for production deployment
# Usage: .\scripts\lock-dependencies.ps1

$ErrorActionPreference = "Stop"

Write-Host "Generating locked dependencies with hashes..." -ForegroundColor Cyan

# Create a temporary virtual environment
$tempVenv = ".venv-lock-temp"
if (Test-Path $tempVenv) {
    Remove-Item -Recurse -Force $tempVenv
}

Write-Host "Creating temporary virtual environment..." -ForegroundColor Yellow
py -3 -m venv $tempVenv

Write-Host "Installing pip-tools..." -ForegroundColor Yellow
& "$tempVenv\Scripts\python" -m pip install --quiet --upgrade pip pip-tools

Write-Host "Compiling locked requirements..." -ForegroundColor Yellow
& "$tempVenv\Scripts\pip-compile" --generate-hashes --output-file=requirements-locked.txt pyproject.toml

Write-Host "Cleaning up temporary environment..." -ForegroundColor Yellow
Remove-Item -Recurse -Force $tempVenv

Write-Host "`nLocked dependencies written to requirements-locked.txt" -ForegroundColor Green
Write-Host "Install with: pip install --require-hashes -r requirements-locked.txt" -ForegroundColor Green
Write-Host "`nRemember to commit requirements-locked.txt to version control." -ForegroundColor Yellow
