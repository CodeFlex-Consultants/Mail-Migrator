"""Replace network clients with a deterministic in-memory fake in unit tests."""
from __future__ import annotations
import sys
import types

sys.modules.setdefault("imapclient", types.SimpleNamespace(IMAPClient=object))
