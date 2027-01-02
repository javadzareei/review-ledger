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

from review_ledger.providers import PROVIDERS, BriefError

# A run of key characters with at least one digit and one letter, so that a long word or a
# kebab-case name such as "sk-loading-spinner-container" is not taken for a key.
_MIXED = r"(?=[A-Za-z_-]*[0-9])(?=[0-9_-]*[A-Za-z])"
_SECRET = re.compile(
    r"(?P<private_key>(?s:-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----.*?"
    r"(?:-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----|\Z)))"
    # A key may follow "_" and may end in "-" (also right before a word character), so neither
    # end can be a plain word boundary.
    r"|(?<![A-Za-z0-9])(?:(?P<github>gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"
    r"|(?P<google>AIza[A-Za-z0-9_-]{35})|(?P<xai>xai-[A-Za-z0-9_-]{24,})"
    r"|(?P<aws>(?:AKIA|ASIA)[A-Z0-9]{16})"
    # Anthropic keys also start with "sk-", so they come before the OpenAI pattern.
    r"|(?P<anthropic>sk-ant-" + _MIXED + r"[A-Za-z0-9_-]{32,})"
    r"|(?P<openai>sk-(?:proj-|svcacct-|admin-)?" + _MIXED + r"[A-Za-z0-9_-]{32,})"
    r"|(?P<slack>xox[abeoprs]-[0-9]{6,}-[A-Za-z0-9-]{10,}|xapp-[0-9]-[A-Z0-9]{6,}-[0-9]{6,}-[A-Za-z0-9]{20,}"
    r"|https://hooks\.slack\.com/services/T[A-Z0-9]{6,}/B[A-Z0-9]{6,}/[A-Za-z0-9]{20,})"
    r"|(?P<stripe>(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{20,}|whsec_[A-Za-z0-9]{24,})"
    r"|(?P<sendgrid>SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{30,})"
    r"|(?P<gitlab>gl(?:pat|dt|rt|ptt|soat)-[A-Za-z0-9_-]{20,})"
    r"|(?P<huggingface>hf_(?=[A-Za-z0-9]*[A-Z])(?=[A-Za-z0-9]*[a-z])[A-Za-z0-9]{30,})"
    r"|(?P<pypi>pypi-AgE[A-Za-z0-9_-]{50,})"
    r"|(?P<npm>npm_[A-Za-z0-9]{36,})"
    r"|(?P<google_oauth>GOCSPX-[A-Za-z0-9_-]{24,})"
    r"|(?P<jwt>eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}))"
    r"(?:(?!\w)|(?<=-))"
    # The name may be part of a longer one (GEMINI_API_KEY, geminiApiKey) or a quoted key.
    r"|(?P<assignment>(?im:(?:api[_-]?key|client[_-]?secret|access[_-]?token"
    r"|secret[_-]?access[_-]?key|auth[_-]?token)[\"']?\s*[:=]\s*"
    r"[\"'][A-Za-z0-9_+./=-]{20,}[\"']))"
    r"|(?P<authorization>(?i:authorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic|token)\s+)"
    r"[A-Za-z0-9._~+/-]{16,}=*)"
)
# ``NAME=value`` (.env, .npmrc, .pypirc), ``name: value`` (YAML) and ``"name": "value"`` (JSON,
# TOML, settings files) under a credential-like name, quoted or not, and passwords in connection
# URLs. These shapes also occur in ordinary code, so a match counts only after
# ``_bare_value_counts`` or ``_url_password_counts`` has looked at the value; only the value is
# redacted.
_BARE_NAME = re.compile(
    r"(?im:(?:api[_-]?key|client[_-]?secret|access[_-]?token"
    r"|secret[_-]?access[_-]?key|secret[_-]?key|auth[_-]?token|private[_-]?key"
    r"|password|passwd|passphrase|secret|token)[\"']?\s*[:=][ \t]*[\"']?)"
)
# The value after a name is the whole run of key characters, never a part of it. A run is found
# once and reused for every name inside it, so "password=password=..." stays linear.
_VALUE_RUN = re.compile(r"[A-Za-z0-9_+./=-]*")
_VALUE_END = frozenset("\"'#,;&)]}>")
# ``&`` and ``#`` are also part of passwords. Inside quotes no character of ``_VALUE_END`` except the
# closing quote ends the value.
_QUOTED_RUN = {
    '"': re.compile(r"[A-Za-z0-9_+./=#,;&)\]}>'-]*"),
    "'": re.compile(r"[A-Za-z0-9_+./=#,;&)\]}>\"-]*"),
}


def _joined_run(stop: str) -> re.Pattern[str]:
    """A run of key characters that goes on after ``#`` and ``&`` unless ``stop`` matches after the ``&``."""
    return re.compile(rf"[A-Za-z0-9_+./=-]*(?:(?:&(?:amp;)?+(?!{stop})|#)[A-Za-z0-9_+./=-]*)*")


# Outside quotes a shell command after "&&" ends the value: "&&run-it", "&& run-it", "&&NAME=x".
_NEXT_COMMAND = r"&(?:[\s&]|$|[a-z0-9_./-]+(?=[\s;&|)\"']|$)|[A-Za-z_][A-Za-z0-9_]*=)"
_JOINED_RUN = _joined_run(_NEXT_COMMAND)
# After ``name=`` the next parameter of a query string ends it too: "?token=...&page=2". Only a name that is
# written like one counts, since a base64 value can hold "&t2Np7=" as well.
_QUERY_RUN = _joined_run(
    _NEXT_COMMAND + r"|(?:[a-z_][a-z_.-]*(?:[0-9]{1,2}[a-z_.-]*)?|[A-Z][A-Z0-9_]*|[a-z]+(?:[A-Z][a-z0-9]+)+)="
)
_JOINTS = re.compile(r"[\"'#,;&)\]}>]+")
_URL_PASSWORD = re.compile(
    r"(?i:(?<![A-Za-z0-9+.-])[a-z][a-z0-9+.-]*://)(?P<url_user>[^\s:/@\"'<>\[\]]*):"
    r"(?P<url_value>[^\s:/@\"'<>]+)@"
)
_PLACEHOLDERS = frozenset({"password", "passwd", "pass", "pwd", "secret", "changeme"})
# A value made only of lowercase words, such as "settings.api_token_value2", is a name in code.
_WORD_PATH = re.compile(r"[a-z]+[0-9]*(?:[._-][a-z]+[0-9]*)+")
# Mixed-case member references are more ambiguous than lowercase paths. Recognize only
# familiar code-reference roots, word-shaped components and short numeric suffixes.
_CODE_ROOTS = frozenset({"self", "this", "settings", "config", "response"})
_CODE_WORD = re.compile(r"[A-Z]?[a-z]{2,}+[0-9]{0,2}(?:(?:[A-Z][a-z]++|[A-Z]{2,4}(?![a-z]))[0-9]{0,2})*+")
# The key in a reference such as "/run/secrets/db2#DB_PASSWORD".
_WORD = re.compile(r"[a-z]+[0-9]*|[A-Z][a-z]+|[A-Z]+(?:_[A-Z0-9]+)*")
_ENV_NAME = re.compile(r"[A-Z0-9_]+")
# One part of a path written like a name. The parts are checked one by one: a single expression
# for the whole path backtracks exponentially on parts that fit both cases, such as "/0/0/0".
_PATH_PART = re.compile(r"[a-z0-9._-]+|[A-Z0-9_]+")
_RULES = {
    "private_key": "private key block",
    "github": "GitHub token pattern",
    "google": "Google API key pattern",
    "xai": "xAI key pattern",
    "aws": "AWS access key pattern",
    "anthropic": "Anthropic key pattern",
    "openai": "OpenAI key pattern",
    "slack": "Slack token pattern",
    "stripe": "Stripe key pattern",
    "sendgrid": "SendGrid key pattern",
    "gitlab": "GitLab token pattern",
    "huggingface": "Hugging Face token pattern",
    "pypi": "PyPI token pattern",
    "npm": "npm token pattern",
    "google_oauth": "Google OAuth client secret pattern",
    "jwt": "JSON Web Token pattern",
    "assignment": "credential assignment",
    "authorization": "authorization header",
    "bare_assignment": "credential assignment",
    "url_password": "password in a URL",
}


def _is_path(value: str) -> bool:
    """Whether ``value`` is a path such as /run/secrets/db_password, every part written like a name."""
    return value.startswith("/") and all(
        _PATH_PART.fullmatch(part) for part in value[1:].split("/")
    )


def _url_password_counts(match: re.Match[str]) -> bool:
    """Whether the password of a ``_URL_PASSWORD`` match is a secret, not a placeholder."""
    value = match.group("url_value")
    # Placeholders such as ${PASSWORD}, <password>, {password}, %s, ***, ..., the word
    # "password" itself and a password equal to the user name (guest:guest) stay, so
    # documentation and examples can still be reviewed.
    return not (
        value[0] in "$<{*"
        or value[0] == "%" and not re.match(r"%[0-9A-Fa-f]{2}", value)
        or not any(c.isalnum() for c in value)
        or set(value.lower()) <= {"x"}
        or value.lower() in _PLACEHOLDERS
        or value == match.group("url_user")
    )


def _is_name(value: str) -> bool:
    """Whether ``value`` is a path or a dotted name in code: where a secret is kept, not the secret."""
    return _is_path(value) or _WORD_PATH.fullmatch(value) is not None


def _is_code_reference(value: str) -> bool:
    root, dot, members = value.partition(".")
    return bool(dot and root in _CODE_ROOTS) and all(
        _CODE_WORD.fullmatch(word) for member in members.split(".") for word in member.split("_")
    )


def _bare_value_counts(value: str, *, code_assignment: bool = False) -> bool:
    """Whether a value after a credential name is long and opaque enough to be a secret."""
    if len(value) < 20 or not (any(c.isdigit() for c in value) and any(c.isalpha() for c in value)):
        return False
    # A path such as /run/secrets/db_password is where a secret is kept, not the secret. Base64
    # keys also contain "/", so a path counts only when every part is written like a name. The same
    # holds for names joined by "#" or "&", such as "/run/secrets/db2#password".
    if code_assignment and _is_code_reference(value):
        return False
    parts = [part for part in _JOINTS.split(value) if part]
    return not (
        any(_is_name(part) for part in parts)
        and all(_is_name(part) or _WORD.fullmatch(part) for part in parts)
    )


class _Run:
    """The characters after a credential name that can belong to its value."""

    def __init__(self, pattern: re.Pattern[str], text: str, start: int) -> None:
        self.end = pattern.match(text, start).end()
        follower = text[self.end] if self.end < len(text) else " "
        self.ends_well = follower.isspace() or follower in _VALUE_END
        # The last digit and the last letter of the run decide for every name inside it, so the
        # run is read once, not once per name.
        last_digit = last_alpha = -1
        for i in range(self.end - 1, start - 1, -1):
            if last_digit < 0 and text[i].isdigit():
                last_digit = i
            elif last_alpha < 0 and text[i].isalpha():
                last_alpha = i
            if last_digit >= 0 and last_alpha >= 0:
                break
        self.last_mixed = min(last_digit, last_alpha)

    def counts_from(self, text: str, start: int, *, code_assignment: bool = False) -> bool:
        """Whether the part of the run from ``start`` on is a secret."""
        return (
            self.ends_well
            and self.last_mixed >= start
            and _bare_value_counts(text[start : self.end], code_assignment=code_assignment)
        )


def _long_run(name: re.Match[str], text: str, quotes_before: int) -> re.Pattern[str]:
    """Choose how far the value after ``name`` can reach, from its quote, its separator and its name.

    ``quotes_before`` counts that quote on the line before it. An odd number means that the quote can end a
    string, as in ``"/login?token="+value``, and that no value starts there.
    """
    start, last = name.end(), name.group()[-1]
    if last in _QUOTED_RUN and not (quotes_before % 2 and text[start : start + 1] in tuple("+,;)]}>")):
        return _QUOTED_RUN[last]
    if last != "=":
        return _JOINED_RUN
    # An environment variable (DB_PASSWORD=...) is not in a query string, so "&t2=" is part of its value.
    begin = name.start()
    while begin and (text[begin - 1].isalnum() or text[begin - 1] in "_.-"):
        begin -= 1
    in_query = begin and text[begin - 1] in "?&"
    return _QUERY_RUN if in_query or not _ENV_NAME.fullmatch(text, begin, start - 1) else _JOINED_RUN


def _code_target_boundary(text: str, start: int) -> bool:
    """Recognize bare assignment names or dotted Python-style attribute targets."""
    if start == 0 or text[start - 1].isspace():
        return True
    if text[start - 1] != ".":
        return False
    begin = start
    while begin and (text[begin - 1].isalnum() or text[begin - 1] in "_."):
        begin -= 1
    return (begin == 0 or text[begin - 1].isspace()) and re.fullmatch(
        r"(?:[A-Za-z_][A-Za-z0-9_]*\.)+", text[begin:start]
    ) is not None


def _checked_spans(text: str) -> list[tuple[int, int, str]]:
    """Find the values to refuse and redact as ``(start, end, rule)``, in order and not overlapping."""
    found: list[tuple[int, int, str]] = []
    # The newest run of each kind. A run that starts inside another one of its kind has the same end, so
    # each kind reads the text once.
    runs: dict[re.Pattern[str], _Run] = {}
    quotes = dict.fromkeys(_QUOTED_RUN, 0)
    counted_to = quotes_to = -1
    for name in _BARE_NAME.finditer(text):
        start = name.end()
        before = text[max(quotes_to, 0) : start - 1]
        quotes_to = start - 1
        if "\n" in before:
            before = before[before.rindex("\n") :]
            quotes = dict.fromkeys(quotes, 0)
        for quote in quotes:
            # The marks of a triple-quoted string say nothing about the strings inside it.
            quotes[quote] += before.count(quote) - 3 * before.count(quote * 3)
        # Once a value counts it covers the rest of the run, so later names inside it add nothing.
        if start <= counted_to:
            continue
        # The mixed-case exemption is for unquoted code assignments, not query
        # parameters, quoted values or environment variables.
        left = name.group().rstrip()
        code_assignment = (
            left.endswith("=")
            and not left[:-1].strip().isupper()
            and _code_target_boundary(text, name.start())
            and not any(count % 2 for count in quotes.values())
        )
        # The short run still decides too, so a longer one never hides what it finds.
        counts, end = False, start
        for pattern in (_VALUE_RUN, _long_run(name, text, quotes.get(text[start - 1], 0))):
            run = runs.get(pattern)
            if run is None or start > run.end:
                run = runs[pattern] = _Run(pattern, text, start)
            counts = counts or run.counts_from(text, start, code_assignment=code_assignment)
            end = max(end, run.end)
        if counts:
            counted_to = end
            found.append((start, end, _RULES["bare_assignment"]))
    for url in _URL_PASSWORD.finditer(text):
        if _url_password_counts(url):
            found.append((*url.span("url_value"), _RULES["url_password"]))
    found.sort()
    spans: list[tuple[int, int, str]] = []
    for span in found:
        if not spans or span[0] >= spans[-1][1]:
            spans.append(span)
    return spans


def _redact_checked(text: str) -> str:
    """Replace only the values that ``_checked_spans`` finds, keeping the names and URLs around them."""
    out: list[str] = []
    last = 0
    for start, end, _rule in _checked_spans(text):
        out.append(text[last:start])
        out.append(_MARKER)
        last = end
    out.append(text[last:])
    return "".join(out)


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
    if ".." in path.parts:
        raise BriefError(f"give the attachment policy as an absolute path, without '..': {path}")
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
    if provider is not None and (not isinstance(provider, str) or provider not in PROVIDERS):
        raise BriefError(f"attachment policy provider must be one of: {', '.join(sorted(PROVIDERS))}")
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
            for value in (api_key, *(env.get(cls.api_key_env) for cls in PROVIDERS.values()))
            if value and len(value.strip()) >= MIN_KEY_CHARS
        }, key=len, reverse=True)
        self._keys = tuple(re.compile(re.escape(key)) for key in keys)

    def check(self, text: str, *, source: str = "") -> None:
        """Identify the rejected input and rule without echoing the credential."""
        match = _SECRET.search(text)
        checked = _checked_spans(text)
        if match and match.lastgroup:
            rule = _RULES[match.lastgroup]
        elif any(key.search(text) for key in self._keys):
            rule = "configured API key"
        elif checked:
            rule = checked[0][2]
        else:
            return
        location = f" in {self.text(source)!r}" if source else ""
        raise BriefError(f"potential credential in review input{location} ({rule})")

    def text(self, value: str) -> str:
        """Redact known keys and recognizable credential patterns."""
        for key in self._keys:
            value = key.sub(_MARKER, value)
        return _redact_checked(_SECRET.sub(_MARKER, value))

    def clean(self, value: Any) -> Any:
        """Recursively sanitize provider data before serialization."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            return [self.clean(item) for item in value]
        if isinstance(value, dict):
            return {self.text(name): self.clean(item) for name, item in value.items()}
        return value
