"""Platform-appropriate data directory paths."""
from __future__ import annotations

import os
import sys
from pathlib import Path


def platform_data_dir() -> Path:
    """Return the platform-appropriate application data directory.

    Windows: %LOCALAPPDATA% (e.g. C:\\Users\\...\\AppData\\Local)
    macOS: ~/Library/Application Support
    Linux: $XDG_DATA_HOME or ~/.local/share
    """
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data)
        return Path.home() / "AppData" / "Local"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg)
    return Path.home() / ".local" / "share"
