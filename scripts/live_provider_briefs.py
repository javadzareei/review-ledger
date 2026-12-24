"""Write the quickstart's two briefs, their policies and its model names for the live provider check.

The briefs go to the queue. The rest goes to a new temporary directory outside the repository, and its name
is printed.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
QUICKSTART_FILE = "review_ledger/triage.py"
#: One module a week, so that the weekly run also reviews the package.
FILES = (
    QUICKSTART_FILE,
    "review_ledger/_security.py",
    "review_ledger/providers/gemini.py",
    "review_ledger/providers/base.py",
    "review_ledger/_sarif.py",
    "review_ledger/brief.py",
)
#: Asked only when a model of the quickstart is busy, which can last for days on the free tier.
SPARE_MODEL = "gemini-3.5-flash-lite"


def replace(text: str, old: str, new: str) -> str:
    if old not in text:
        raise SystemExit(f"the example brief or the README no longer contains {old!r}")
    return text.replace(old, new)


def first_match(pattern: str, text: str) -> str:
    match = re.search(pattern, text, re.MULTILINE)
    if match is None:
        raise SystemExit(f"the README's quickstart no longer matches {pattern!r}")
    return match.group(1)


def write(out: Path, week: int, root: Path = ROOT) -> str:
    """Prepare everything below ``out`` and the queue, and return the file under review."""
    file = FILES[week % len(FILES)]
    queue = root / "reviews/queue/briefs"
    queue.mkdir(parents=True, exist_ok=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()

    review = (root / "examples/briefs/REV-001.md").read_text(encoding="utf-8")
    review = replace(review, "<git-sha>", sha)
    focus = "edge cases in Markdown fence parsing and triage escalation"
    review = replace(review, focus, "errors and missed edge cases")
    (queue / "REV-001.md").write_text(replace(review, QUICKSTART_FILE, file), encoding="utf-8")
    check = (root / "examples/briefs/CHK-001.md").read_text(encoding="utf-8")
    (queue / "CHK-001.md").write_text(replace(check, QUICKSTART_FILE, file), encoding="utf-8")

    answer = "reviews/queue/answers/REV-001.md"
    for name, attachments in (("policy-1", [file]), ("policy-2", [file, answer])):
        policy = {"provider": "gemini", "attachments": attachments}
        (out / f"{name}.json").write_text(json.dumps(policy), encoding="utf-8")

    readme = (root / "README.md").read_text(encoding="utf-8")
    models = [
        first_match(r'^export REVIEW_LEDGER_MODEL="(gemini-[\w.-]+)"$', readme),
        first_match(r'^review-ledger brief run --only CHK-001 .*--model "(gemini-[\w.-]+)"$', readme),
        SPARE_MODEL,
    ]
    (out / "models.txt").write_text("\n".join(models) + "\n", encoding="utf-8")
    return file


if __name__ == "__main__":
    out = Path(tempfile.mkdtemp(prefix="live-provider-"))
    print("Under review:", write(out, dt.datetime.now(dt.UTC).isocalendar().week), file=sys.stderr)
    print(out)
