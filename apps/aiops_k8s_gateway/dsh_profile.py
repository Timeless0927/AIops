"""Deployment-owned profile digest bound to the plugin owner's admission."""

from __future__ import annotations

import json
import math
import re
import time
from pathlib import Path
from typing import Any


class DshProfileAdmission:
    """Read a trusted manifest on each input; never accept browser profile data."""

    def __init__(self, manifest_path: str, registry: Any) -> None:
        self._manifest_path, self._registry = manifest_path, registry

    def __call__(self) -> str:
        try:
            digest, snapshot = self.read_manifest()
            current = self._registry.revalidate_admission(snapshot)
            if current != snapshot:
                raise ValueError("Admission snapshot changed")
            return digest
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise ValueError("Deployed dsh profile is unavailable or no longer admitted") from exc

    def read_manifest(self, *, deadline=None, monotonic=time.monotonic) -> tuple[str, dict]:
        """Read deployment-owned files without opening a database connection."""
        def check_deadline():
            if deadline is not None and (type(deadline) not in (int, float)
                    or not math.isfinite(deadline) or monotonic() >= deadline):
                raise ValueError("Profile preparation deadline exceeded")
        try:
            check_deadline()
            if not self._manifest_path:
                raise ValueError("Missing profile manifest")
            with Path(self._manifest_path).open("rb") as source:
                raw = source.read(128 * 1024 + 1)
            check_deadline()
            if len(raw) > 128 * 1024:
                raise ValueError("Oversized profile manifest")
            value = json.loads(raw)
            if not isinstance(value, dict) or set(value) != {"profile_digest", "admission_snapshot"}:
                raise ValueError("Invalid profile manifest")
            digest, snapshot = value["profile_digest"], value["admission_snapshot"]
            if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
                raise ValueError("Invalid profile digest")
            if (not isinstance(snapshot, dict) or set(snapshot) != {"plugins", "snapshot_digest"}
                    or not isinstance(snapshot["plugins"], list)):
                raise ValueError("Invalid admission snapshot")
            check_deadline()
            return digest, snapshot
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise ValueError("Deployed dsh profile is unavailable or no longer admitted") from exc
