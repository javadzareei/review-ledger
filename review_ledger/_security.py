"""File and credential checks shared by the review commands."""

from __future__ import annotations

import errno
import json
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from review_ledger.providers import BriefError

_SECRET = re.compile(
    r"(?P<private_key>(?s:-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----.*?"
    r"(?:-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----|\Z)))"
    r"|\b(?:(?P<github>gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"
    r"|(?P<google>AIza[A-Za-z0-9_-]{35})|(?P<xai>xai-[A-Za-z0-9_-]{24,})"
    r"|(?P<aws>AKIA[A-Z0-9]{16}))\b"
    r"|(?P<assignment>(?im:\b(?:api[_-]?key|client[_-]?secret|access[_-]?token)\s*[:=]\s*"
    r"[\"'][A-Za-z0-9_+./=-]{20,}[\"']))"
)
_RULES = {
    "private_key": "private key block",
    "github": "GitHub token pattern",
    "google": "Google API key pattern",
    "xai": "xAI key pattern",
    "aws": "AWS access key pattern",
    "assignment": "credential assignment",
}
_MARKER = "[REDACTED]"
MIN_KEY_CHARS = 16


def terminal_text(value: str, *, keep: str = "") -> str:
    """Show control characters as escapes so model or file text cannot drive a terminal or a CI log.

    ANSI escape sequences, carriage returns, bidirectional overrides and, unless they are
    named in ``keep``, line breaks are printed as ``\\x1b``-style escapes instead of being sent as is.
    """
    out: list[str] = []
    for ch in value:
        if ch.isprintable() or ch in keep:
            out.append(ch)
        elif ch == "\t":
            out.append(" ")
        else:
            code = ord(ch)
            out.append(f"\\x{code:02x}" if code < 0x100 else f"\\u{code:04x}")
    return "".join(out)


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


def read_no_follow(root: Path, rel: str, max_bytes: int | None = None) -> bytes:
    """Read ``root/rel`` without following a symbolic link at any step below ``root``.

    Each directory is opened relative to the one before it with ``O_NOFOLLOW``, so a path swapped
    for a link after the earlier checks is refused instead of read. Raises ``ValueError`` for a link,
    a non-regular file, or a file larger than ``max_bytes``.
    """
    parts = Path(rel).parts
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not parts:
        raise ValueError(f"not a file: {rel!r}")
    if not nofollow or os.open not in os.supports_dir_fd:
        # No dir_fd support (Windows): fall back to the lexical checks the callers already did.
        fd = os.open(root.joinpath(*parts), os.O_RDONLY | getattr(os, "O_BINARY", 0) | nofollow)
    else:
        flags = os.O_RDONLY | nofollow | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(root, flags | getattr(os, "O_DIRECTORY", 0))
        try:
            for part in parts[:-1]:
                try:
                    nxt = os.open(part, flags | getattr(os, "O_DIRECTORY", 0), dir_fd=fd)
                except OSError as exc:
                    raise ValueError(
                        f"path goes through a symbolic link or a missing folder: {rel!r}"
                    ) from exc
                os.close(fd)
                fd = nxt
            try:
                nxt = os.open(parts[-1], flags | getattr(os, "O_NONBLOCK", 0), dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.EMLINK):
                    raise ValueError(f"symbolic links are not allowed: {rel!r}") from None
                raise
        finally:
            os.close(fd)
        fd = nxt
    with os.fdopen(fd, "rb") as handle:
        details = os.fstat(handle.fileno())
        if not stat.S_ISREG(details.st_mode):
            raise ValueError(f"not a regular file: {rel!r}")
        if max_bytes is not None and details.st_size > max_bytes:
            raise ValueError(f"file is larger than {max_bytes} bytes: {rel!r}")
        data = handle.read() if max_bytes is None else handle.read(max_bytes + 1)
    if max_bytes is not None and len(data) > max_bytes:
        raise ValueError(f"file is larger than {max_bytes} bytes: {rel!r}")
    return data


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
        # Real provider keys are 39 characters or longer. A short value such as "test" or "none"
        # is a placeholder; matching it would refuse ordinary briefs and blank out ordinary words.
        keys = sorted({
            value.strip()
            for value in (api_key, env.get("GEMINI_API_KEY"), env.get("XAI_API_KEY"))
            if value and len(value.strip()) >= MIN_KEY_CHARS
        }, key=len, reverse=True)
        self._keys = tuple(re.compile(re.escape(key)) for key in keys)

    def check(self, text: str, *, source: str = "") -> None:
        """Identify the rejected input and rule without echoing the credential."""
        match = _SECRET.search(text)
        if match and match.lastgroup:
            rule = _RULES[match.lastgroup]
        elif any(key.search(text) for key in self._keys):
            rule = "configured API key"
        else:
            return
        location = f" in {self.text(source)!r}" if source else ""
        raise BriefError(f"potential credential in review input{location} ({rule})")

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
