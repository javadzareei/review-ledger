"""File and credential checks shared by the review commands."""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from review_ledger.providers import BriefError

_SECRET = re.compile(
    r"(?s:-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----.*?(?:-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----|\Z))"
    r"|\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}"
    r"|AIza[A-Za-z0-9_-]{35}|xai-[A-Za-z0-9_-]{24,}|AKIA[A-Z0-9]{16})\b"
    r"|(?im:\b(?:api[_-]?key|client[_-]?secret|access[_-]?token)\s*[:=]\s*"
    r"[\"'][A-Za-z0-9_+./=-]{20,}[\"'])"
)
_MARKER = "[REDACTED]"


def _check_entry(entry: Path, *, is_target: bool, output: bool) -> bool:
    """Validate one existing path entry; return False when it does not exist."""
    try:
        details = entry.lstat()
    except FileNotFoundError:
        return False
    mode = details.st_mode
    if stat.S_ISLNK(mode):
        raise ValueError(f"symbolic links are not allowed: {entry}")
    if not (stat.S_ISDIR(mode) or is_target and stat.S_ISREG(mode)):
        raise ValueError(f"path is not a regular file or directory: {entry}")
    if output and is_target and (not stat.S_ISREG(mode) or details.st_nlink != 1):
        raise ValueError(f"output must be a regular unlinked file: {entry}")
    return True


def checked_path(path: Path, root: Path | None = None, *, output: bool = False) -> Path:
    """Check lexical containment and reject symlinks at the target or below an approved root."""
    absolute = path.absolute()
    if ".." in absolute.parts:
        raise ValueError(f"parent traversal is not allowed: {path}")
    if root is None:
        _check_entry(absolute, is_target=True, output=output)
        return absolute.resolve()
    root_abs = root.absolute()
    if ".." in root_abs.parts:
        raise ValueError(f"parent traversal is not allowed: {root}")
    _check_entry(root_abs, is_target=False, output=False)
    resolved_root = root_abs.resolve()
    rel_parts: tuple[str, ...] | None = None
    if absolute.is_relative_to(resolved_root):
        rel_parts = absolute.relative_to(resolved_root).parts
    else:
        for prefix in reversed([absolute, *absolute.parents]):
            if not prefix.is_symlink() and prefix.resolve() == resolved_root:
                rel_parts = absolute.relative_to(prefix).parts
                break
    if rel_parts is None:
        raise ValueError(f"path is outside its approved root: {path}")
    if not rel_parts:
        _check_entry(resolved_root, is_target=True, output=output)
        return resolved_root
    current = resolved_root
    for idx, part in enumerate(rel_parts):
        current /= part
        if not _check_entry(current, is_target=(idx == len(rel_parts) - 1), output=output):
            break
    return resolved_root.joinpath(*rel_parts)


def attachment_policy(path: Path, root: Path) -> tuple[str | None, frozenset[str]]:
    """Read exact approved repository paths and an optional provider from an external JSON file."""
    policy = checked_path(path)
    if policy.is_relative_to(root.resolve()):
        raise BriefError("the attachment policy must be outside the reviewed repository")
    try:
        value = json.loads(policy.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise BriefError("cannot read attachment policy as JSON") from None
    if not isinstance(value, dict) or value.keys() - {"provider", "attachments"}:
        raise BriefError("attachment policy must contain attachments and optionally provider")
    paths = value.get("attachments")
    provider = value.get("provider")
    if provider is not None and provider not in ("gemini", "grok"):
        raise BriefError("attachment policy provider must be gemini or grok")
    if not isinstance(paths, list) or any(
        not isinstance(p, str) or not p or Path(p).is_absolute() or ".." in Path(p).parts
        or p != Path(p).as_posix()
        for p in paths
    ):
        raise BriefError("attachment policy requires exact repository-relative file paths")
    return provider, frozenset(paths)


class SecretFilter:
    """Reject recognizable secrets in inputs and redact sensitive provider output."""

    def __init__(self, environ: Mapping[str, str] | None = None, api_key: str = "") -> None:
        env = os.environ if environ is None else environ
        keys = sorted({
            value for value in (api_key, env.get("GEMINI_API_KEY"), env.get("XAI_API_KEY")) if value
        }, key=len, reverse=True)
        self._keys = tuple(re.compile(
            re.escape(key) if len(key) >= 8 else rf"(?<![\w-]){re.escape(key)}(?![\w-])"
        ) for key in keys)

    def check(self, text: str) -> None:
        """Reject a sensitive input without reproducing it in the error."""
        if _SECRET.search(text) or any(key.search(text) for key in self._keys):
            raise BriefError("potential credential in review input")

    def text(self, value: str) -> str:
        """Redact known keys and recognizable credential patterns."""
        for key in self._keys:
            value = key.sub(_MARKER, value)
        return _SECRET.sub(_MARKER, value)

    def clean(self, value: Any) -> Any:
        """Recursively sanitize provider data before serialization."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            return [self.clean(item) for item in value]
        if isinstance(value, dict):
            return {self.text(name): self.clean(item) for name, item in value.items()}
        return value
