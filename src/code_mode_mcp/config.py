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


def builtin_servers() -> dict[str, dict]:
    """Servers that ship with maxx. Override or disable them in servers.json
    (e.g. "brain": {"disabled": true}), or set "builtins": false to drop all."""
    import sys
    py = sys.executable
    out = {
        "brain": {"command": py, "args": ["-m", "code_mode_mcp.brain"],
                  "env": {"CODE_MODE_HOME": str(HOME_DIR)}},
        "web": {"command": py, "args": ["-m", "code_mode_mcp.web"]},
    }
    if os.environ.get("ANTHROPIC_API_KEY"):
        out["ai"] = {"command": py, "args": ["-m", "code_mode_mcp.ai_server"],
                     "env": {"ANTHROPIC_API_KEY": "${ANTHROPIC_API_KEY}"}}
    return out


def load_config(path: Path | None = None) -> dict[str, dict]:
    path = path or config_path()
    data = json.loads(path.read_text()) if path.exists() else {}
    servers = dict(data.get("mcpServers", data if "builtins" not in data else {}))
    if data.get("builtins", True) is not False:
        for name, spec in builtin_servers().items():
            servers.setdefault(name, spec)
    servers.pop("builtins", None)
    out = {}
    for name, spec in servers.items():
        if not isinstance(spec, dict) or spec.get("disabled"):
            continue
        missing: set = set()
        spec = _expand(spec, missing)
        if missing:
            spec["_missing_env"] = sorted(missing)  # names only, never values
        out[name] = spec
    return out
