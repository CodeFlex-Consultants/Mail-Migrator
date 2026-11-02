#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

python_cmd=""
for cmd in python3.15 python3.16 python3 python; do
    if command -v "$cmd" &>/dev/null; then
        version=$("$cmd" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || echo "0.0")
        major=${version%%.*}; minor=${version##*.}
        if (( major == 3 && minor >= 15 )); then python_cmd="$cmd"; break; fi
    fi
done
[[ -z "$python_cmd" ]] && { echo "Error: Python 3.15+ is required but not found."; exit 1; }

venv_dir=".venv"
python_bin="$venv_dir/bin/python"

[[ -f "$python_bin" ]] || "$python_cmd" -m venv "$venv_dir"

requirements="requirements.txt"
stamp="$venv_dir/requirements.sha256"

if [[ -f "$requirements" ]]; then
    current_hash=$(sha256sum "$requirements" 2>/dev/null | cut -d' ' -f1 || shasum -a 256 "$requirements" | cut -d' ' -f1)
    installed_hash=$(cat "$stamp" 2>/dev/null || echo "")

    if [[ "$current_hash" != "$installed_hash" ]]; then
        "$python_bin" -m pip install --disable-pip-version-check -q -r "$requirements"
        echo "$current_hash" > "$stamp"
    fi
fi

exec "$python_bin" -m mail_migrator "$@"
