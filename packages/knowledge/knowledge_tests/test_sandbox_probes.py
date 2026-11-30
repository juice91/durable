"""The extraction sandbox's probes. The child process runs them under the audit hook; here one runs unhooked
with the operating-system call replaced, to check what it asks for."""

from __future__ import annotations

import os

from eap_knowledge.sandbox import _PROBES


def test_the_chmod_probe_asks_for_owner_only_permissions(monkeypatch, tmp_path):
    asked: list[int] = []
    monkeypatch.setattr(os, "chmod", lambda path, mode: asked.append(mode))

    _PROBES["fs:chmod"](tmp_path / "victim")

    assert len(asked) == 1
    assert asked[0] & 0o077 == 0  # nothing for the group or for others
