"""The target file: how to reach and control one build. The runner reads nothing else about the build."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

RESTARTABLE = ("worker", "all", "none")


class TargetError(Exception):
    pass


@dataclass
class ProcessSpec:
    command: list[str]
    env: dict[str, str] = field(default_factory=dict)
    ready_line: str | None = None
    ready_http: str | None = None
    cwd: str | None = None
    env_unset: list[str] = field(default_factory=list)


@dataclass
class Target:
    name: str
    base_url: str
    auth_header: str
    auth_value: str  # with {tenant}
    worker: ProcessSpec | None
    api: ProcessSpec | None = None
    fake_server_allow_env: str = ""
    restartable: Literal["worker", "all", "none"] = "worker"

    def auth_for(self, tenant: str) -> str:
        return self.auth_value.replace("{tenant}", tenant)


_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_TOP = {"name", "base_url", "auth", "api", "worker", "env", "fake_server_allow_env", "restartable"}
_PROC = {"command", "env", "ready_line", "ready_http", "cwd", "env_unset"}


def _expand(text: str, env: Mapping[str, str], path: Path) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in env:
            raise TargetError(f"{path.name}: the variable ${{{name}}} is not set")
        return env[name]

    return _VAR.sub(replace, text)


def _process(path: Path, key: str, raw: Any, shared_env: dict[str, str]) -> ProcessSpec:
    if not isinstance(raw, dict):
        raise TargetError(f"{path.name}: {key} must be a mapping")
    unknown = set(raw) - _PROC
    if unknown:
        raise TargetError(f"{path.name}: {key}.{sorted(unknown)[0]}: unknown field (allowed: {', '.join(sorted(_PROC))})")
    command = raw.get("command")
    if not isinstance(command, list) or not command:
        raise TargetError(f"{path.name}: {key}.command must be a non-empty list")
    if not (raw.get("ready_line") or raw.get("ready_http")):
        raise TargetError(f"{path.name}: {key} needs `ready_line` or `ready_http`")
    return ProcessSpec(
        command=[str(part) for part in command],
        env={**shared_env, **{str(k): str(v) for k, v in (raw.get("env") or {}).items()}},
        ready_line=raw.get("ready_line"),
        ready_http=raw.get("ready_http"),
        cwd=raw.get("cwd"),
        env_unset=[str(v) for v in (raw.get("env_unset") or [])],
    )


def load_target(path: Path, env: Mapping[str, str]) -> Target:
    """Read a target file; `${VAR}` is replaced from `env` (a missing variable is an error naming it)."""
    path = Path(path)
    data = yaml.safe_load(_expand(path.read_text(), env, path))
    if not isinstance(data, dict):
        raise TargetError(f"{path.name}: a target file is a YAML mapping")
    unknown = set(data) - _TOP
    if unknown:
        raise TargetError(f"{path.name}: {sorted(unknown)[0]}: unknown field (allowed: {', '.join(sorted(_TOP))})")
    for required in ("name", "base_url", "auth", "worker"):
        if required not in data:
            raise TargetError(f"{path.name}: {required} is required")
    auth = data["auth"]
    if not isinstance(auth, dict) or not {"header", "value"} <= set(auth):
        raise TargetError(f"{path.name}: auth needs `header` and `value`")
    restartable = data.get("restartable", "worker")
    if restartable not in RESTARTABLE:
        raise TargetError(f"{path.name}: restartable must be one of {', '.join(RESTARTABLE)}, got {restartable!r}")
    shared_env = {str(k): str(v) for k, v in (data.get("env") or {}).items()}
    return Target(
        name=str(data["name"]),
        base_url=str(data["base_url"]).rstrip("/"),
        auth_header=str(auth["header"]),
        auth_value=str(auth["value"]),
        worker=_process(path, "worker", data["worker"], shared_env),
        api=_process(path, "api", data["api"], shared_env) if data.get("api") else None,
        fake_server_allow_env=str(data.get("fake_server_allow_env") or ""),
        restartable=restartable,
    )
