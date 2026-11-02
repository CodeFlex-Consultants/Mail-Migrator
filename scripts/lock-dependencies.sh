#!/usr/bin/env bash
# Generate locked dependencies with hashes for production deployment
# Usage: ./scripts/lock-dependencies.sh

set -e

echo "Generating locked dependencies with hashes..."

# Create a temporary virtual environment
temp_venv=".venv-lock-temp"
if [ -d "$temp_venv" ]; then
    rm -rf "$temp_venv"
fi

echo "Creating temporary virtual environment..."
python3 -m venv "$temp_venv"

echo "Installing pip-tools..."
"$temp_venv/bin/python" -m pip install --quiet --upgrade pip pip-tools

echo "Compiling locked requirements..."
"$temp_venv/bin/pip-compile" --generate-hashes --output-file=requirements-locked.txt pyproject.toml

echo "Cleaning up temporary environment..."
rm -rf "$temp_venv"

echo ""
echo "Locked dependencies written to requirements-locked.txt"
echo "Install with: pip install --require-hashes -r requirements-locked.txt"
echo ""
echo "Remember to commit requirements-locked.txt to version control."
