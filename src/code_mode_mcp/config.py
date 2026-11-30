"""Loads the list of downstream MCP servers.

Same shape as Claude Desktop's config:
  {"mcpServers": {"google": {"command": "uvx", "args": [...], "env": {...}},
                  "remote": {"url": "https://...", "headers": {...}}}}

Any string may contain ${VAR}; it is filled from this process's environment,
so secrets can live in env vars instead of the file.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

HOME_DIR = Path(os.environ.get("CODE_MODE_HOME", Path.home() / ".config" / "maxx"))
_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def config_path() -> Path:
    return Path(os.environ.get("CODE_MODE_CONFIG", HOME_DIR / "servers.json")).expanduser()


def workflows_dir() -> Path:
    return Path(os.environ.get("CODE_MODE_WORKFLOWS", HOME_DIR / "workflows")).expanduser()


def _expand(value, missing: set):
    if isinstance(value, str):
        def sub(m):
            name = m.group(1)
            if name not in os.environ:
                missing.add(name)
                return ""
            return os.environ[name]
        return _VAR.sub(sub, value)
    if isinstance(value, list):
        return [_expand(v, missing) for v in value]
    if isinstance(value, dict):
        return {k: _expand(v, missing) for k, v in value.items()}
    return value


def load_config(path: Path | None = None) -> dict[str, dict]:
    path = path or config_path()
    if not path.exists():
        return {}
    data = json.loads(path.read_text())
    servers = data.get("mcpServers", data)
    out = {}
    for name, spec in servers.items():
        if spec.get("disabled"):
            continue
        missing: set = set()
        spec = _expand(spec, missing)
        if missing:
            spec["_missing_env"] = sorted(missing)  # names only, never values
        out[name] = spec
    return out
