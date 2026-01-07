"""Deterministic merge utilities for layered signature packs.

This project uses a layered configuration approach:

- A stable global signature pack (shared across issuers)
- Issuer-specific overrides (quarantined)

We merge the two deterministically and feed the merged pack into the
extractor's `apply_signatures()`.

IMPORTANT: This module does NOT contain any ML logic.
"""

from __future__ import annotations

from typing import Any, Dict


def deep_merge(base: Any, override: Any) -> Any:
    """Deep-merge override into base deterministically.

    Rules:
    - dict: merge keys recursively
    - list: append unique items (preserve order)
    - everything else: override wins if not None, else base
    """
    if override is None:
        return base

    # dict merge
    if isinstance(base, dict) and isinstance(override, dict):
        out: Dict[str, Any] = dict(base)
        for k, v in override.items():
            if k in out:
                out[k] = deep_merge(out[k], v)
            else:
                out[k] = v
        return out

    # list merge
    if isinstance(base, list) and isinstance(override, list):
        out = list(base)
        for item in override:
            if item not in out:
                out.append(item)
        return out

    # scalar override
    return override
