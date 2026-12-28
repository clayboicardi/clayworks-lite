#!/usr/bin/env python3
"""On-demand PR review via the Claude Messages API.

Triggered by a PR comment such as:

    /review model=opus effort=xhigh focus=security max_tokens=48000
    Extra instructions for the reviewer go here, after the flags.

Runs in GitHub Actions (see .github/workflows/claude-review.yml) or locally:

    python3 .github/review/review.py --pr 67 --comment "/review model=haiku effort=low" --no-post

(The workflow calls `python`: setup-python puts that on the runner's PATH.)
"""

from __future__ import annotations

import argparse
import base64
import contextvars
import fnmatch
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

import anthropic

HERE = Path(__file__).resolve().parent
CONFIG = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
COMMENT_LIMIT = 60000  # GitHub caps comment bodies at 65536 characters
TASK_BUDGET_BETA = "task-budgets-2026-03-13"
BOT_LOGIN = "github-actions[bot]"  # the workflow's GITHUB_TOKEN identity; only its comments are touched
SCAN_MARKER = "<!-- claude-review:scan-notice -->"  # secret-scan notices: own marker, so they never collapse a review
USAGE_MARKER = "<!-- claude-review:usage -->"
FOOTER_START = "\n\n---\n<sub>"  # where a review's footer begins; truncation keeps everything from here on
WRITE_ROLES = ("admin", "maintain", "write")  # who may spend the API key: real repository write access
FLAG_RE = re.compile(r"^([a-z_]+)=(\S+)$")
MODEL_ID_RE = re.compile(r"^claude-[a-z0-9][a-z0-9.\-]{0,60}$")  # also keeps the comment marker safe
# A full model ID is accepted only for a family and version that takes adaptive thinking and effort (4.6 and
# later), since call_model always sends both: Claude 4.5 and earlier reject adaptive thinking with a 400.
ADAPTIVE_ID_RE = re.compile(r"^claude-(?:opus|sonnet|haiku|fable|mythos)-(\d+)(?:-(\d{1,2}))?(?:-\d{8})?$")
KNOWN_FLAGS = {"model", "effort", "focus", "max_tokens", "scan"}


def id_version(model_id: str) -> tuple[int, int] | None:
    """(major, minor) of a full Claude model ID ("claude-sonnet-4-6" -> (4, 6)); None for any other shape."""
    m = ADAPTIVE_ID_RE.match(model_id)
    return (int(m.group(1)), int(m.group(2) or 0)) if m else None


def adaptive_capable(model_id: str) -> bool:
    v = id_version(model_id)
    return v is not None and v >= (4, 6)


def xhigh_capable(model_id: str) -> bool:
    """Effort xhigh arrived with Claude 4.7; the API rejects it on 4.6 as a hard error."""
    v = id_version(model_id)
    return v is not None and v >= (4, 7)


class UsageError(Exception):
    pass


class ReviewTimeout(BaseException):
    """Raised by the deadline alarm. BaseException so the SDK's retry loop (`except Exception`) can't swallow it."""


def arm_deadline(seconds: int) -> None:
    """Interrupt the run at `seconds` so a failure comment is posted before the workflow job is killed.

    SIGALRM exists on the Linux runner; where it doesn't (local Windows runs) the job timeout is the only bound.
    """
    if hasattr(signal, "SIGALRM"):
        def fire(signum, frame):
            raise ReviewTimeout()
        signal.signal(signal.SIGALRM, fire)
        signal.alarm(seconds)


def disarm_deadline() -> None:
    if hasattr(signal, "SIGALRM"):
        signal.alarm(0)


# --------------------------------------------------------------------------- gh


GH_TIMEOUT = CONFIG["limits"].get("gh_timeout_seconds", 300)  # one stalled GitHub call must not eat the whole job


def gh(*args: str, payload: dict | None = None, check: bool = True) -> str:
    try:
        result = subprocess.run(
            ["gh", *args],
            input=json.dumps(payload).encode("utf-8") if payload is not None else None,
            capture_output=True,  # bytes: text=True would turn a bare \r inside a line into a newline
            timeout=GH_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"gh {' '.join(args[:3])} timed out after {GH_TIMEOUT}s") from None
    stdout = result.stdout.decode("utf-8", errors="replace")
    if check and result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace")
        raise RuntimeError(f"gh {' '.join(args[:3])} failed: {stderr.strip()[:500]}")
    return stdout


def react(repo: str, comment_id: str | None, content: str) -> None:
    if not comment_id:
        return
    try:
        gh("api", "-X", "POST", f"repos/{repo}/issues/comments/{comment_id}/reactions",
           "-f", f"content={content}")
    except RuntimeError as e:  # a missing reaction must not fail the review, but must not be silent
        print(f"::warning::Could not add the {content} reaction: {e}", file=sys.stderr)


COLLAPSE_MUTATION = (
    "mutation($id: ID!) { minimizeComment(input: {subjectId: $id, classifier: OUTDATED}) "
    "{ minimizedComment { isMinimized } } }"
)
VISIBILITY_QUERY = "query($ids: [ID!]!) { nodes(ids: $ids) { ... on IssueComment { id isMinimized } } }"
MAX_COLLAPSE = 20  # collapse at most this many visible earlier comments per run, newest first
VISIBILITY_CHUNK = 100  # GitHub's nodes(ids:) limit per query


def still_visible(node_ids: list[str], limit: int = MAX_COLLAPSE) -> list[str]:
    """Of these comment node IDs (newest first), the ones GitHub has not already minimized, at most `limit`.

    The window applies to *visible* comments, not to raw history, so old visible ones are never starved
    by a long run of already-collapsed ones. One query per VISIBILITY_CHUNK ids, not one mutation each.
    """
    visible: list[str] = []
    for i in range(0, len(node_ids), VISIBILITY_CHUNK):
        args = ["api", "graphql", "-f", f"query={VISIBILITY_QUERY}"]
        for node_id in node_ids[i:i + VISIBILITY_CHUNK]:
            args += ["-f", f"ids[]={node_id}"]
        nodes = json.loads(gh(*args))["data"]["nodes"]
        visible += [n["id"] for n in nodes if n and not n.get("isMinimized")]
        if len(visible) >= limit:
            break
    return visible[:limit]


def post_review_comment(repo: str, pr: str, marker: str, body: str, collapse_previous: bool = True,
                        also_collapse: tuple = ()) -> None:
    """Post a NEW comment, then collapse this marker's earlier ones as outdated.

    A new comment (not an edit of an old one) is what wakes the desktop app's PR monitor, and it
    keeps each review next to the commits it covers. Collapsing the older ones keeps the PR tidy.
    It is best-effort end to end (finding the old comments included) and never fails the review.
    Error and usage notices pass collapse_previous=False so a transient failure never hides the
    last good review; the next successful review collapses them too.
    """
    body = f"{marker}\n{body}"
    if len(body) > COMMENT_LIMIT:
        # cut the model's text, never the footer after it (model, tokens, cost, request ID)
        cut = body.rfind(FOOTER_START)
        footer = body[cut:] if cut != -1 and len(body) - cut <= 4000 else ""
        note = "\n\n_(comment truncated to fit GitHub's size limit; full text is in the workflow log)_"
        body = body[:COMMENT_LIMIT - len(footer) - len(note)] + note + footer
    previous: list[str] = []
    if collapse_previous:
        try:  # filter in Python, never in a jq expression built from commenter-controlled text
            pages = json.loads(gh("api", "--paginate", "--slurp", f"repos/{repo}/issues/{pr}/comments") or "[]")
            matches = [c["node_id"] for page in pages for c in page
                       if (c.get("user") or {}).get("login") == BOT_LOGIN
                       and (c.get("body") or "").startswith((marker, *also_collapse))]
            previous = still_visible(matches[::-1])  # newest first
        except Exception as e:  # noqa: BLE001 - cosmetic; the review below must still be posted
            print(f"::warning::Could not check earlier review comments before posting: {e}", file=sys.stderr)
    gh("api", "-X", "POST", f"repos/{repo}/issues/{pr}/comments", "--input", "-", payload={"body": body})
    for node_id in previous:
        try:
            gh("api", "graphql", "-f", f"id={node_id}", "-f", f"query={COLLAPSE_MUTATION}")
        except Exception as e:  # noqa: BLE001 - cosmetic; never fail a posted review
            # Stop at the first failure: a token that cannot minimize will not succeed on the rest either.
            print(f"::warning::Could not collapse an earlier review comment (skipping the rest): {e}", file=sys.stderr)
            break


# ------------------------------------------------------------------- parsing


def usage_text() -> str:
    d = CONFIG["defaults"]
    budget_text = ", ".join(f"{k} {v['max_tokens']:,}" for k, v in CONFIG["effort_budgets"].items())
    return (
        "**Usage:** `/review [model=...] [effort=...] [focus=...] [max_tokens=...]` "
        "then optional free-text instructions on the following lines.\n\n"
        f"- `model`: {', '.join(CONFIG['models'])} (default `{d['model']}`), or a full `claude-...` model ID (Claude 4.6 or later)\n"
        f"- `effort`: {', '.join(CONFIG['efforts'])} (default `{d['effort']}`)\n"
        f"- `focus`: {', '.join(available_focuses())} (default `{d['focus']}`)\n"
        f"- `scan`: on or off (default `{d['scan']}`). On refuses to send a diff that looks like it contains credentials\n"
        f"- `max_tokens`: hard output cap, integer up to {CONFIG['limits']['max_tokens_cap']}; thinking counts toward it. "
        f"Default depends on effort: {budget_text} (full `claude-...` IDs: at most "
        f"{CONFIG['limits']['custom_model_max_tokens']:,}). "
        f"Pacing (`task_budget`) needs at least "
        f"{CONFIG['limits']['task_budget_min'] + CONFIG['limits']['task_budget_headroom']:,}; "
        "an explicit `max_tokens=` also turns off the automatic retry, since you set the cap"
    )


def available_focuses() -> list[str]:
    return sorted(p.stem for p in (HERE / "prompts").glob("*.md"))


def parse_comment(body: str) -> tuple[dict, str]:
    lines = body.strip().splitlines()
    first = lines[0].split()
    if not first or first[0] != "/review":
        raise UsageError("Comment must start with `/review`.")
    opts = dict(CONFIG["defaults"])
    note_words: list[str] = []
    in_flags = True
    for tok in first[1:]:
        if in_flags and re.fullmatch(r"[a-z_]+=", tok):  # `max_tokens=` or `max_tokens= 5000`: never silently the default
            key = tok[:-1]
            raise UsageError(f"Option `{key}` needs a value, written with no space after `=`." if key in KNOWN_FLAGS
                             else f"Unknown option `{key}`.")
        m = FLAG_RE.match(tok) if in_flags else None
        if m:
            key, val = m.groups()
            if key not in KNOWN_FLAGS:
                raise UsageError(f"Unknown option `{key}`.")
            opts[key] = val
        else:
            in_flags = False
            note_words.append(tok)
    note = " ".join(note_words)
    rest = "\n".join(lines[1:]).strip()
    note = "\n".join(x for x in (note, rest) if x)

    if opts["model"] in CONFIG["models"]:
        model_id = CONFIG["models"][opts["model"]]["id"]
        prices = CONFIG["models"][opts["model"]]
    elif MODEL_ID_RE.match(str(opts["model"])):
        model_id, prices = opts["model"], None
        if id_version(model_id) is None:
            raise UsageError(f"Unrecognized model ID `{model_id}`: use `claude-<opus|sonnet|haiku|fable|mythos>-<version>`.")
        if not adaptive_capable(model_id):
            raise UsageError(f"Model `{model_id}` doesn't take adaptive thinking (full IDs: Claude 4.6 or later only).")
    else:
        raise UsageError(f"Unknown model `{opts['model']}`.")
    if opts["effort"] not in CONFIG["efforts"]:
        raise UsageError(f"Unknown effort `{opts['effort']}`.")
    if opts["effort"] == "xhigh" and id_version(model_id) is not None and not xhigh_capable(model_id):
        raise UsageError(f"Effort `xhigh` needs Claude 4.7 or later; `{model_id}` takes low, medium, high or max.")
    if opts["focus"] not in available_focuses():
        raise UsageError(f"Unknown focus `{opts['focus']}`.")
    if opts["scan"] not in ("on", "off"):
        raise UsageError("`scan` must be `on` or `off`.")
    explicit_max = None
    if opts.get("max_tokens"):
        try:
            explicit_max = int(opts["max_tokens"])
        except ValueError:
            raise UsageError("`max_tokens` must be an integer.")
        if not 1024 <= explicit_max <= CONFIG["limits"]["max_tokens_cap"]:
            raise UsageError(f"`max_tokens` must be between 1024 and {CONFIG['limits']['max_tokens_cap']}.")

    parsed = {
        "model_key": opts["model"], "model_id": model_id, "prices": prices,
        "effort": opts["effort"], "focus": opts["focus"], "explicit_max": explicit_max, "scan": opts["scan"] == "on",
        "task_budget_ok": bool(prices and prices.get("task_budget")),
    }
    parsed["max_tokens"], parsed["task_budget"] = budgets(parsed, opts["effort"])
    return parsed, note


def budgets(opts: dict, effort: str) -> tuple[int, int | None]:
    """(hard max_tokens, task_budget or None) for an effort level.

    Adaptive thinking has no provable upper bound, so no fixed max_tokens can promise a
    review. Two layers instead: task_budget tells the model its ceiling so it paces itself
    and finishes, and max_tokens sits well above it as a backstop. Billing is for tokens
    actually generated, so the higher cap costs nothing unless it is used.
    """
    cfg = CONFIG["effort_budgets"][effort]
    default_cap = cfg["max_tokens"]
    if not opts["task_budget_ok"]:  # model ID not in the table: output limit unknown, stay conservative
        default_cap = min(default_cap, CONFIG["limits"]["custom_model_max_tokens"])
    max_tokens = opts["explicit_max"] or default_cap
    lim = CONFIG["limits"]
    task_budget = min(cfg["task_budget"], max(max_tokens // 2, lim["task_budget_min"]))
    if not opts["task_budget_ok"] or max_tokens < lim["task_budget_min"] + lim["task_budget_headroom"]:
        task_budget = None
    return max_tokens, task_budget


def estimate_cost(prices: dict | None, usages: list) -> float | None:
    """Approximate USD for the completed attempts, or None for models without a price table."""
    if not prices:
        return None
    usd = 0.0
    for u in usages:
        in_rate, out_rate = prices["input_per_mtok"], prices["output_per_mtok"]
        if u.input_tokens > prices.get("long_prompt_threshold_tokens", float("inf")):
            in_rate, out_rate = prices["long_input_per_mtok"], prices["long_output_per_mtok"]
        usd += (u.input_tokens * in_rate + u.output_tokens * out_rate) / 1e6
    return usd


def lower_effort(effort: str, model_id: str = "") -> str | None:
    """The next effort down; `xhigh` is skipped for a model too old for it (Claude 4.6 takes max but not xhigh)."""
    i = CONFIG["efforts"].index(effort)
    lower = CONFIG["efforts"][i - 1] if i > 0 else None
    if lower == "xhigh" and id_version(model_id) is not None and not xhigh_capable(model_id):
        return lower_effort(lower, model_id)
    return lower


def call_model(client: anthropic.Anthropic, opts: dict, effort: str, system: str, user: str):
    """One streamed request at the given effort. Returns (message, request_id)."""
    max_tokens, task_budget = budgets(opts, effort)
    kwargs: dict = dict(
        model=opts["model_id"],
        max_tokens=max_tokens,
        thinking={"type": "adaptive"},
        output_config={"effort": effort},
        system=system,
        messages=[{"role": "user", "content": user}],
    )
    try:
        if task_budget:
            kwargs["output_config"] = {"effort": effort, "task_budget": {"type": "tokens", "total": task_budget}}
            stream_cm = client.beta.messages.stream(betas=[TASK_BUDGET_BETA], **kwargs)
        else:
            stream_cm = client.messages.stream(**kwargs)
        with stream_cm as stream:
            msg = stream.get_final_message()
    except anthropic.BadRequestError as e:
        # A model that rejects task_budget still gets a review, just without pacing.
        # Covers the field itself or a retired/rejected beta header; anything else is re-raised.
        if task_budget and re.search(r"task[_\- ]?budget|anthropic-beta|\bbeta\b", e.message, re.I):
            print(f"::warning::{opts['model_id']} rejected task_budget; retrying without it: {e.message[:200]}",
                  file=sys.stderr)
            kwargs["output_config"] = {"effort": effort}
            with client.messages.stream(**kwargs) as stream:
                msg = stream.get_final_message()
        else:
            raise
    return msg, stream.request_id or "n/a"


# ---------------------------------------------------------------------- diff


def diff_lines(text: str) -> list[str]:
    """Split on \\n only, so U+2028, \\x0b and similar inside a line cannot start a fake 'line' that escapes
    the scan or shifts line numbers. Trailing \\r (CRLF files) is dropped."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [ln.rstrip("\r") for ln in lines]


GIT_ESCAPES = {"a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, '"': 34}
GIT_FIELD_RE = re.compile(r'"(?:[^"\\]|\\.)*"|\S+')


def unquote_git(token: str) -> str:
    """Undo Git's C-style quoting of a path (core.quotePath): \\303\\251 -> e-acute, \\t, \\\\, \\"."""
    if not (len(token) >= 2 and token[0] == token[-1] == '"'):
        return token
    body, out, i = token[1:-1], bytearray(), 0
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            if nxt in "01234567":
                digits, j = "", i + 1
                while j < len(body) and len(digits) < 3 and body[j] in "01234567":
                    digits += body[j]
                    j += 1
                out.append(int(digits, 8) & 0xFF)
                i = j
                continue
            if nxt in GIT_ESCAPES:
                out.append(GIT_ESCAPES[nxt])
                i += 2
                continue
        out += ch.encode("utf-8")
        i += 1
    return out.decode("utf-8", errors="replace")


GIT_QUOTED = r'"(?:[^"\\]|\\.)*"'
# both sides quoted, or exactly one: an unquoted side runs to the quoted one (it may hold " b/" itself)
HEADER_SIDES_RES = (re.compile(f"({GIT_QUOTED}) ({GIT_QUOTED})"), re.compile(f"(a/.*) ({GIT_QUOTED})"),
                    re.compile(f"({GIT_QUOTED}) (b/.*)"))


def _strip_side(path: str, prefix: str) -> str:
    return path[len(prefix):] if path.startswith(prefix) else path


def header_paths(header: str) -> tuple[str, str] | None:
    """(old, new) path of a `diff --git` header line, quoted or not; None when the line can't be split for sure.

    Git quotes only unusual characters, so an unquoted `a/src b/x b/src b/x` names one file `src b/x` (both halves
    agree) but `a/p b/q b/r` could be `p b/q` -> `r` or `p` -> `q b/r`: that is left to the section's
    rename/copy/---/+++ lines, which name one path each (`section_paths`)."""
    rest = header[len("diff --git "):].rstrip("\r\n")  # a trailing space can be part of an unquoted path
    if '"' in rest:
        m = next(filter(None, (pattern.fullmatch(rest) for pattern in HEADER_SIDES_RES)), None)
        if not m:
            return None
        return _strip_side(unquote_git(m.group(1)), "a/"), _strip_side(unquote_git(m.group(2)), "b/")
    if not rest.startswith("a/") or " b/" not in rest:
        return None
    if rest.count(" b/") == 1:
        old, new = rest[2:].split(" b/")
        return old, new
    half = (len(rest) - 5) // 2  # `a/P b/P`: the same path on both sides splits exactly in the middle
    if (len(rest) - 5) % 2 == 0 and rest[2 + half:half + 5] == " b/" and rest[2:2 + half] == rest[half + 5:]:
        return rest[2:2 + half], rest[half + 5:]
    return None


# metadata lines that name exactly one path each: (line start, side, prefix the path carries)
_PATH_LINES = (("rename from ", "old", ""), ("copy from ", "old", ""), ("--- ", "old", "a/"),
               ("rename to ", "new", ""), ("copy to ", "new", ""), ("+++ ", "new", "b/"))


def _line_path(text: str, prefix: str) -> str | None:
    """The one path a metadata line names ("rename to X", "+++ b/X"), quoted or not; None for /dev/null."""
    text = text.rstrip("\r").rstrip("\t")
    if len(text) >= 2 and text[0] == text[-1] == '"':
        text = unquote_git(text)
    if text == "/dev/null":
        return None
    return _strip_side(text, prefix) if prefix else text


def section_paths(section: str) -> tuple[str | None, str | None] | None:
    """(old, new) path of one file's diff section, and every path it names; None (unknown) if no line says.

    The header decides when it can be split for sure; otherwise the rename/copy/---/+++ lines before the first
    hunk do. A side that only /dev/null names (an added or deleted file) is the other side's path."""
    lines = section.split("\n")
    header = lines[0].rstrip("\r")
    sides: dict[str, str | None] = {"old": None, "new": None}
    renamed = False
    for line in lines[1:]:
        if line.startswith("@@"):  # the metadata ends at the first hunk
            break
        for start, side, prefix in _PATH_LINES:
            if line.startswith(start):
                path = _line_path(line[len(start):], prefix)
                if path is not None and sides[side] is None:
                    sides[side] = path
                renamed = renamed or not start.startswith(("---", "+++"))
                break
    parsed = header_paths(header)
    certain = parsed is not None and ('"' in header or header.count(" b/") == 1)
    old, new = sides["old"], sides["new"]
    if certain or (old is None and new is None):
        return parsed  # a symmetric `a/P b/P` split is used only when no line names the path
    if renamed and (old is None or new is None):
        return None  # a rename or copy that names only one side: withheld, not guessed
    if not renamed:  # an unrenamed file has one path; /dev/null on one side means it was added or deleted
        old = new = new or old
    return old, new


def split_diff(diff: str) -> list[tuple[str, str]]:
    """Return [(path, section_text)] for each file in a unified diff. `path` is the new path, or the raw header line
    when the section does not say (`section_paths` is None): that never matches an exclusion, so it is sent and
    scanned, unless `is_private` withholds it."""
    raw_sections, current = [], []
    for line in re.findall(r"[^\n]*\n|[^\n]+", diff):
        if line.startswith("diff --git ") and current:
            raw_sections.append("".join(current))
            current = []
        current.append(line)
    if current:
        raw_sections.append("".join(current))
    out = []
    for section in raw_sections:
        paths = section_paths(section) if section.startswith("diff --git ") else None
        out.append((paths[1] if paths and paths[1] else section.split("\n", 1)[0].strip(), section))
    return out


def number_lines(section: str) -> str:
    """Prefix added/context lines with their new-file line number (L<n>|)."""
    out, new_ln = [], None
    for line in diff_lines(section):
        m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
        if m:
            new_ln = int(m.group(1))
            out.append(line)
        elif new_ln is None:
            out.append(line)
        elif line.startswith("-"):
            out.append(f"     | {line}")
        elif line.startswith("\\"):
            out.append(line)
        else:
            out.append(f"L{new_ln}| {line}")
            new_ln += 1
    return "\n".join(out) + "\n"


def diff_git_path(header: str) -> str:
    """Destination path from a `diff --git` header line alone (the raw text when it can't be split for sure)."""
    paths = header_paths(header)
    return paths[1] if paths else header[len("diff --git "):].rstrip("\r\n")


def _matches(path: str, patterns) -> bool:
    return any(fnmatch.fnmatch(path, pat) or fnmatch.fnmatch(os.path.basename(path), pat) for pat in patterns)


def is_excluded(path: str) -> bool:
    return _matches(path, CONFIG["exclude_paths"])


PRIVATE_LABEL = "(a private file, name withheld)"
REPO_ROOT = HERE.parents[1]


def is_private(section: str, ignored: "set[str] | frozenset[str]" = frozenset()) -> bool:
    """A file whose name and contents must never reach the API: one of its decoded paths (old or new, so a rename
    out of a private directory counts) matches config `private_paths` or is in `ignored` (what .gitignore ignores).
    Fails closed: a section whose paths can't be read is private."""
    paths = section_paths(section)
    pats = CONFIG.get("private_paths", [])
    if paths is None:
        return True
    return any(p is not None and (_matches(p, pats) or p in ignored) for p in paths)


def git_run(args: list[str], input: bytes | None = None) -> subprocess.CompletedProcess:
    """git in the checkout, bounded like `gh`: a stall or a missing git binary is a RuntimeError that says so."""
    try:
        return subprocess.run(["git", *args], input=input, capture_output=True, cwd=REPO_ROOT, timeout=GH_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"git {args[0]} timed out after {GH_TIMEOUT}s") from None
    except OSError as e:
        raise RuntimeError(f"git {args[0]} could not run: {e}") from None


TRACKED_LOOKUP_LIMIT = 40


def tracked_on_base(repo: str, base: str, path: str) -> bool:
    """Whether the PR's base branch already has this file (GitHub contents API). Any failure to tell counts as no,
    so the file stays withheld."""
    try:
        gh("api", "-X", "GET", f"repos/{repo}/contents/{urllib.parse.quote(path)}", "-f", f"ref={base}", "--silent")
        return True
    except RuntimeError as e:
        if "HTTP 404" not in str(e):
            print(f"::warning::Could not check whether {base} tracks a withheld file: {e}", file=sys.stderr)
        return False


def ignored_paths(raw_diff: str, repo: str = "", base: str = "") -> set[str]:
    """The diff's paths that the checked-out (default-branch) .gitignore files ignore (`git check-ignore
    --no-index`) and that the default branch does not track: a file a PR force-adds past .gitignore (an .env,
    personal exports) is private, while a long-tracked file that happens to match a pattern is reviewed as usual.
    Off when config `withhold_gitignored` is false. Known limit: the ignore rules are the checkout's (the default
    branch), so a PR into another base whose own .gitignore differs can have a new file withheld; the review says how
    many were, and the reverse (a path only the base ignores) is reviewed. A PR adding more than
    TRACKED_LOOKUP_LIMIT ignored paths has them all withheld without asking GitHub about each. Fails closed per path:
    when git can't answer for a path (one
    beyond a symbolic link or inside a submodule makes `check-ignore` exit 128), that path is withheld and the rest
    of the review goes ahead."""
    if not CONFIG.get("withhold_gitignored", True):
        return set()
    paths = sorted({p for _, section in split_diff(raw_diff) for p in (section_paths(section) or ()) if p})
    if not paths:
        return set()

    def check(batch: list[str]) -> set[str] | None:  # None: git could not answer for this batch
        res = git_run(["check-ignore", "--no-index", "-z", "--stdin"], input=("\0".join(batch) + "\0").encode())
        if res.returncode not in (0, 1):  # 1: none ignored
            print(f"::warning::git check-ignore failed: {res.stderr.decode('utf-8', 'replace').strip()[:300]}",
                  file=sys.stderr)
            return None
        return {p for p in res.stdout.decode("utf-8", "replace").split("\0") if p}

    ignored = check(paths)
    if ignored is None:  # find the paths git can't answer for, and withhold those
        ignored = set()
        for p in paths:
            one = check([p])
            ignored |= {p} if one is None else one
    if not ignored:
        return ignored
    if repo and base:  # the PR's base can differ from the default-branch checkout: ask GitHub about the base itself
        if len(ignored) > TRACKED_LOOKUP_LIMIT:  # one API call each would outrun the deadline: withhold them all
            print(f"::warning::{len(ignored)} ignored paths; withholding all without per-file lookups", file=sys.stderr)
            return ignored
        return {p for p in ignored if not tracked_on_base(repo, base, p)}
    listed = git_run(["ls-files", "-z", "--", *(f":(literal){p}" for p in sorted(ignored))])
    if listed.returncode != 0:  # can't tell which are tracked: withhold them all
        print(f"::warning::git ls-files failed: {listed.stderr.decode('utf-8', 'replace').strip()[:300]}", file=sys.stderr)
        return ignored
    return ignored - set(listed.stdout.decode("utf-8", "replace").split("\0"))


def build_diff(raw: str, ignored: "set[str] | frozenset[str]" = frozenset()) -> tuple[str, list[str]]:
    kept, skipped = [], []
    for path, section in split_diff(raw):
        if is_private(section, ignored):
            skipped.append(PRIVATE_LABEL)  # neither its contents nor its name is sent
        elif is_excluded(path):
            skipped.append(path)
        else:
            kept.append(number_lines(section))
    return "".join(kept), skipped


# ------------------------------------------------------------- secret scan
# The diff, PR title/description and branch names are sent to the Anthropic API. Refuse to send anything
# that looks like a credential. EVERY line of every file that would be sent is scanned (added, removed and
# context lines are all transmitted), after excluding the files that are never sent (lockfiles, images...).
# `str =`, `Final[str] =`, `str | None =`, `string =`: what may sit between `NAME_KEY:` and the value in source files
ANNOTATION_SRC = (r"[A-Za-z_][A-Za-z0-9_.\[\]<>]{0,40}(?:\s*\|\s*[A-Za-z_][A-Za-z0-9_.\[\]<>]{0,40}){0,3}\s*=(?!=)\s*")


BLOCK_INDICATOR = r"[|>](?:[+\-][0-9]?|[0-9][+\-]?)?"  # YAML block scalar header: | > |- >+ |2- >2+ |-2 ...


class AssignedCredential:
    """A quoted assignment `name = "value"` (or `name: "value"`) whose NAME ends in api_key / secret / passwd /
    password / passphrase / pwd / pass / token, optionally followed by delimited words (AWS_SECRET_ACCESS_KEY, DATABASE_PASSWORD_PROD, mytoken)
    but not by glued letters (secretary), and whose VALUE is 20+ characters of [A-Za-z0-9_-+/=.], words of which may be
    separated by single spaces (a passphrase) unless the value reads as prose or the name describes the field.

    Linear time: the lookbehind starts a match only at the beginning of an identifier, so a long run such as
    `token_token_token_...` is consumed once instead of once per `token` inside it, and only the tail of the
    identifier is checked for the keyword.
    """
    ASSIGN = re.compile(r"(?<![A-Za-z0-9_\-])([A-Za-z0-9_\-]+)['\"]?\s*[:=]\s*(?:" + ANNOTATION_SRC + r")?"
                        r"(?:[rRbBuUfF]{1,2})?(['\"])([A-Za-z0-9_\-+/=.]+(?: [A-Za-z0-9_\-+/=.]+){0,15})\2")
    NAME_END = re.compile(r"(?:api[_-]?key|secret|passwd|password|passphrase|pwd|token|(?<![a-z0-9])pass)(?:[_\-][A-Za-z0-9]+)*$", re.I)

    def search(self, text: str):
        for m in self.ASSIGN.finditer(text):
            value = m.group(3)
            if len(value) < 20 or (" " in value and (prose_like(value) or spaced_descriptor(m.group(1)))):
                continue
            tail = self.NAME_END.search(m.group(1)[-200:])
            if tail and not metadata_name(tail.group()) and not exempt_value(value, m.group(2)):
                return m
        return None


# Words a spaced passphrase (`correct horse battery staple`) is very unlikely to hold but a sentence almost always
# does: a quoted value with whitespace counts as a credential only without them.
PROSE_WORDS = frozenset((
    "a an the to of in on at by for from with and or but not no is are was were be been it its this that these those "
    "your you my our their please must should can cannot could will would may enter set use missing invalid required "
    "provided expected").split())


# Words after the credential keyword that make a name describe the credential field rather than hold it
# (`PASSWORD_HINT`, `token_help`). Used only for whitespace-bearing values, which are text more often than secrets.
SPACED_DESCRIPTOR_WORDS = frozenset(
    "HINT PROMPT HELP LABEL MESSAGE MSG TEXT DESCRIPTION DESC PLACEHOLDER QUESTION TITLE ERROR ERR".split())


SPACED_NAME_RE = re.compile(r"(?i)(?:passwd|password|passphrase|pwd|secret|(?<![a-z0-9])pass)(?:[_\-][A-Za-z0-9]+)*$")


def spaced_descriptor(name: str) -> bool:
    """True when a name must not take a whitespace-bearing value as a credential: it doesn't end in a password-family
    word (`token = "identifier string number"` is lexer data, `cache_key = "a b c"` a key), or a descriptor follows
    the credential word (`PASSWORD_HINT`)."""
    if not SPACED_NAME_RE.search(name[-200:]):
        return True
    words = re.split(r"[_\-.]", name.upper())
    last = max((i for i, word in enumerate(words) if any(word.endswith(k) for k in CREDENTIAL_WORDS)), default=-1)
    return any(word in SPACED_DESCRIPTOR_WORDS for word in words[last + 1:])


def prose_like(value: str) -> bool:
    """A whitespace-bearing quoted value that reads as a sentence or a message template, not a passphrase: it holds a
    function word, ends in sentence punctuation, or has a format placeholder (`%s`, `{}`, `{0}`)."""
    words = value.split()
    tail = value.rstrip()[-1:]
    return ((tail != "" and tail in ".?!:,;")
            or any(w.strip(".,;:!?'\"()").lower() in PROSE_WORDS for w in words)
            or bool(re.search(r"%[sdrf]|\{\d*\}", value)))


URL_EXAMPLE_PASSWORD_RE = re.compile(r"(?i)(?:password|passwd|pass|pwd|secret|changeme|example|test|demo)\d{1,6}")
# Only on a local or documentation host is `password123` an example: on `payments-db.corp.internal` it is a weak real one.
EXAMPLE_HOST_RE = re.compile(
    r"(?i)localhost|127(?:\.\d{1,3}){3}|0\.0\.0\.0|\[::1\]|::1|(?:[a-z0-9-]+\.)*(?:localhost|test|example|invalid)"
    r"|(?:[a-z0-9-]+\.)*example\.(?:com|org|net)")
# a local service's stock password, an example only on a local or documentation host (postgres://postgres:postgres@localhost)
LOCAL_DEFAULT_PASSWORDS = frozenset("postgres root admin mysql mongo mongodb redis guest user dev sa".split())
URL_HOST_RE = re.compile(r"\[[^\]\s/]*\]|[^/:?#\s\\'\"`),;<>\]]*")  # stops at the punctuation that follows a URL in text


class UrlCredential:
    """The password of a `scheme://user:<password>@host` URL anywhere on a line (`DATABASE_URL=postgres://app:<password>@db`,
    `redis://:<password>@cache`), whatever the setting is called. A reference (`${DB_PASSWORD}`, `$PW`, `{pw}`, `%s`,
    `<password>`) or placeholder (`password`, `secret`, `****`) is not a credential."""
    def search(self, text: str):
        for user, secret, host in url_passwords(text):
            local_default = EXAMPLE_HOST_RE.fullmatch(host) and (
                URL_EXAMPLE_PASSWORD_RE.fullmatch(secret) or secret == user or secret.lower() in LOCAL_DEFAULT_PASSWORDS)
            if (is_reference(secret, '"') or placeholder_only(secret) or FSTRING_SIMPLE_REF_RE.fullmatch(secret)
                    or local_default
                    or (secret.startswith("{")  # {os.getenv('DB_PASSWORD')}, or `{ ... }` with inner padding
                        and is_fstring_reference(re.sub(r"(?<=\{)\s+|\s+(?=\})", "", secret)))
                    or JS_MEMBER_REF_RE.fullmatch(secret)  # ${process.env.DB_PASSWORD}
                    or re.fullmatch(r"%(?:\([A-Za-z_]\w*\))?[sdr]|\{\d*\}|:[A-Za-z_]\w*", secret)):
                continue
            return secret or True
        return None


BASIC_AUTH_EXAMPLES = frozenset(("Aladdin:open sesame", "test:123\u00a3"))  # RFC 7617 section 2 and 2.1


# a line that continues a string-literal sequence: it starts with a literal, optionally after `+` and a prefix
LITERAL_CONTINUATION_RE = re.compile(r"""\s*(?:\+\s*)?(?:[rRbBuUfF]{1,2})?["'`]""")


class AuthorizationHeader:
    """A credential in an HTTP Authorization header (`Authorization: Bearer <token>`, `"Authorization": "Basic
    <base64>"`, `-H 'Authorization: token ...'`) or a quoted `"Bearer <token>"` literal. The value must be
    credential-shaped: a Basic value that decodes to `user:password`, or a 16+ character token holding a letter and a
    digit. A reference (`$TOKEN`, `{token}`, `${{ secrets.X }}`) or placeholder (`<token>`, `YOUR_TOKEN_HERE`) is not."""
    HEADER = re.compile(r"(?i)(?<![A-Za-z0-9_])authorization['\"`]?\s*[:=,]\s*['\"`]?\s*(bearer|basic|token|bot|digest|apikey|api-key)"
                        r"[ \t]+([A-Za-z0-9._~+/\-]+=*)(?![A-Za-z0-9._~+/\-{}$<])")  # unbounded: JWTs can be long
    LITERAL = re.compile(r"(?i)['\"`](bearer|basic)[ \t]+([A-Za-z0-9._~+/\-]+=*)['\"`]")
    # Digest puts `name=value` fields after the scheme; its `response` (an MD5/SHA-256 hex digest) is the credential
    DIGEST = re.compile(r"(?i)(?<![A-Za-z0-9_])authorization['\"`]?\s*[:=,]\s*['\"`]?\s*digest[ \t]"
                        r"[^\n]{0,2000}?(?<![A-Za-z0-9_])response\s*=\s*\\?\"?([0-9a-f]{32,128})\b", re.I)

    def search(self, text: str):
        # `"Bearer " "A1b2..."` and `"Bearer " + "A1b2..."` build one header: join adjacent same-quote literals
        # \s: the next line's literal counts too; mixed quotes and a prefix on the next literal (b"..." r'...') join
        joined = re.sub(r"""["'`]\s*(?:\+[\s(]*)?(?:[rRbBuUfF]{1,2})?["'`]""", "", text)  # backticks; `+ ("x")` too
        for pattern in (self.HEADER, self.LITERAL):
            for m in (*pattern.finditer(text), *(pattern.finditer(joined) if joined != text else ())):
                if m.group(1).lower() != "digest" and self._credential(m.group(1).lower(), m.group(2)):
                    return m
        for m in (*self.DIGEST.finditer(text), *(self.DIGEST.finditer(joined) if joined != text else ())):
            if not re.fullmatch(r"(.)\1+", m.group(1)):  # all zeros (or one repeated digit) is a fixture sentinel
                return m
        return None

    @staticmethod
    def _credential(scheme: str, value: str) -> bool:
        if placeholder_only(value):
            return False
        if scheme == "basic":
            try:
                raw = base64.b64decode(value + "=" * (-len(value) % 4), validate=True)
            except ValueError:
                raw = b""
            try:
                decoded = raw.decode("utf-8")
            except UnicodeDecodeError:
                decoded = raw.decode("latin-1")  # how requests encodes a non-ASCII user:password
            if ":" in decoded:  # user:password (the user may be empty: the token sits in the password field)
                password = decoded.split(":", 1)[1]
                if decoded in BASIC_AUTH_EXAMPLES:  # the RFC examples reused in every tutorial
                    return False
                return bool(password) and not placeholder_only(password)
        return len(value) >= 16 and bool(re.search(r"[A-Za-z]", value)) and bool(re.search(r"[0-9]", value))


AUTH_HEADER = AuthorizationHeader()


# Source files (and Terraform/HCL, where `local.app_api_key` is a reference) hold expressions on the right of
# `NAME_KEY = ...`; config, env, shell, YAML and Dockerfile lines hold literal values (a password may contain any
# punctuation). The unquoted-value check is stricter in source files.
CODE_FILE_RE = re.compile(
    r"\.(?:jsx?|mjs|cjs|tsx?|py|rb|go|java|kts?|rs|php|cs|swift|c|h|cc|cpp|hpp|scala|lua|pl|vue|svelte|astro|dart|exs?|clj|tf|hcl|groovy|gvy|gradle|sol|zig|mm|hx)$|(?:^|/)Jenkinsfile[^/]*$",
    re.I)
WORDLIKE_SEGMENT_RE = re.compile(r"(?:[A-Z]+|[a-z]+|[A-Z][a-z]+)[0-9]{0,2}")
SCREAMING_RE = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
SEGMENT_SPLIT_RE = re.compile(r"[_\-. ]+")
# Words that only ever appear in placeholders. A value is a placeholder only if EVERY one of its words is one of these
# (or a number / xxx), so a real passphrase that merely contains `here` or `example` is not exempt.
PLACEHOLDER_SEGMENTS = frozenset((
    "your api key secret token password passwd pass pwd here changeme change me replace with example placeholder sample "
    "dummy fake redacted todo insert enter value please in production prod dev test goes put real actual hidden private "
    "public the a an of for this that string text default none null empty unset required").split())
PLACEHOLDER_MASK_RE = re.compile(r"x{2,}|\*+", re.I)  # xxxxxxxx, ********
PLACEHOLDER_NUMBERLIKE_RE = re.compile(r"v?[0-9]+", re.I)  # v2, 123456: allowed next to a placeholder word, never alone
# `$VAR`, `${VAR}`, `${VAR:-default}`, `$(command)`, `{{ template }}`, `<placeholder>`
REF_TOKEN_RE = re.compile(
    r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?[-+=?]([^}]*))?\}|\$([A-Za-z_][A-Za-z0-9_]*)|\$\(([A-Za-z0-9_\-./]*)\)"
    r"|\{\{[A-Za-z0-9_.\-]*\}\}|<[^<>]+>")
REF_SEPARATORS_RE = re.compile(r"[\-_.:/@]*")
# letters and digits interleaved at least twice, in mixed case (R7m2v9Qx2, Str0ngPassw0rd2026): no variable is named so;
# DB_PASSWORD, API_KEY_V2, S3_BUCKET, md5sum, base64Encoded are not
SECRET_SHAPED_NAME_RE = re.compile(r"(?=[A-Za-z0-9]*[a-z])(?=[A-Za-z0-9]*[A-Z])(?:[A-Za-z]+\d+){2,}[A-Za-z]")
ANGLE_RE = re.compile(r"<[^<>]+>")
URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://[^/@\s]+(?:/\S*)?")  # no user:password@ part
PATH_RE = re.compile(r"(?:\.{1,2}/|~/|/)?(?:[a-z0-9._\-]+/)+[a-z0-9._\-]*\.[a-z0-9]{1,6}")  # lowercase dirs + extension
SECRET_SHAPED_RUN_RE = re.compile(r"(?=[A-Za-z0-9_\-+]*[0-9])(?=[A-Za-z0-9_\-+]*[A-Za-z])[A-Za-z0-9_\-+]{16,}")
SECRET_SHAPED_SLASHY_RE = re.compile(r"(?=[A-Za-z0-9_\-+/]*[0-9])(?=[A-Za-z0-9_\-+/]*[A-Za-z])[A-Za-z0-9_\-+/]{16,}")
CREDENTIAL_PARAM_RE = re.compile(
    r"(?i)[?&#;](?:[A-Za-z0-9_.\-]*?[_.\-])??(?P<n>api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|token|key|secret"
    r"|password|passwd|pwd|sig|signature|auth|credential|bearer|jwt)=(?P<v>[^&#\s]{8,})")


METADATA_SUFFIXES = frozenset((
    "EXPIRY EXPIRES EXPIRE EXPIRATION TTL LIFETIME TIMEOUT SECONDS MINUTES HOURS DAYS FILE PATH DIR DIRECTORY LENGTH MIN MAX "
    "REQUIREMENTS POLICY RULES PATTERN REGEX STRENGTH URL URI ENDPOINT HEADER PREFIX NAME TYPE FORMAT ALGORITHM ALG COUNT "
    "ATTEMPTS RETRIES ENABLED DISABLED REQUIRED LOCATION SOURCE PROVIDER SCOPE SCOPES AUDIENCE ISSUER RE RX REGEXP "
    "ID").split())  # KMS_KEY_ID, SECRET_ID: a resource identifier


CREDENTIAL_WORDS = frozenset("KEY SECRET TOKEN PASSWORD PASSWD PWD PASS PASSPHRASE".split())
# JWT_PUBLIC_KEY, ssh_pubkey: public material by name (a private key stored there is still caught by its armor block)
PUBLIC_KEY_NAME_RE = re.compile(r"(?i)(?:public[_\-.]?key|pub[_\-.]?key)$")
OPENSSH_PUBLIC_RE = re.compile(r"(?:ssh-(?:rsa|dss|ed25519)|ecdsa-sha2-nistp\d+|sk-(?:ssh-ed25519|ecdsa-sha2-nistp256)@openssh\.com) AAAA")


def public_key_value(value: str) -> bool:
    """The value really is public-key material, not just stored under a public-sounding name: an OpenSSH public-key
    line, or base64 DER whose outer SEQUENCE opens with another SEQUENCE (SubjectPublicKeyInfo: algorithm, then the
    key). A private key (PKCS#1, PKCS#8, SEC1) opens with an INTEGER version instead, so it is never exempt."""
    v = value.strip().strip("'\"`")
    if OPENSSH_PUBLIC_RE.match(v):
        return True
    if re.fullmatch(r"[A-Za-z0-9_\-]{86,88}={0,2}", v):  # base64url: a VAPID / WebCrypto raw P-256 public point
        try:
            point = base64.urlsafe_b64decode(v + "=" * (-len(v) % 4))
        except ValueError:
            point = b""
        if len(point) == 65 and point[0] == 0x04:  # uncompressed point; a private scalar is 32 bytes
            return True
    try:
        der = base64.b64decode(v + "=" * (-len(v) % 4), validate=True)
    except ValueError:
        return False
    return spki_shaped(der)


def der_header(der: bytes, i: int) -> tuple[int, int] | None:
    """(content length, content start) of the DER element at i, or None when it doesn't parse."""
    if i + 1 >= len(der):
        return None
    first = der[i + 1]
    if first < 0x80:
        return first, i + 2
    n = first & 0x7F
    if not 1 <= n <= 4 or i + 2 + n > len(der):
        return None
    return int.from_bytes(der[i + 2:i + 2 + n], "big"), i + 2 + n


def spki_shaped(der: bytes) -> bool:
    """SubjectPublicKeyInfo: SEQUENCE { algorithm SEQUENCE, subjectPublicKey BIT STRING }, filling the outer SEQUENCE
    exactly. A private key opens with an INTEGER, and EncryptedPrivateKeyInfo follows its algorithm with an OCTET
    STRING, so neither passes."""
    if not der or der[0] != 0x30:
        return False
    outer = der_header(der, 0)
    if not outer or outer[1] + outer[0] != len(der) or outer[1] >= len(der) or der[outer[1]] != 0x30:
        return False
    alg = der_header(der, outer[1])
    if not alg:
        return False
    key_at = alg[1] + alg[0]
    if key_at >= len(der) or der[key_at] != 0x03:
        return False
    key = der_header(der, key_at)
    return bool(key) and key[1] + key[0] == len(der)


def metadata_name(tail: str) -> bool:
    """`TOKEN_EXPIRY_POLICY`, `PASSWORD_MIN_LENGTH`, `API_KEY_FILE`: a name whose qualifiers say it describes a credential
    (when it expires, where it lives, how long it must be) rather than being one. Only the words AFTER the last credential
    keyword count, so `API_KEY_PROVIDER_TOKEN` (which ends in TOKEN again) is a credential. Unlisted words still count."""
    words = re.split(r"[_\-]", tail.upper())
    last = max((i for i, word in enumerate(words) if word in CREDENTIAL_WORDS), default=-1)
    return any(word in METADATA_SUFFIXES for word in words[last + 1:])


def member_path_like(value: str) -> bool:
    """A dotted member path such as `process.env.REACT_APP_API_KEY` or `settings.Database.Password`: only word
    characters and dots, two or more word segments, each an all-upper, all-lower or Capitalised word with at most
    a two-digit number. A random token's segments (`Zx9`, `Yw8Vu7Ts6Rq5Po4Nm3`) are not words."""
    if "." not in value or not re.fullmatch(r"[A-Za-z0-9_.]+", value):
        return False
    segments = [seg for seg in re.split(r"[_.]", value) if seg]
    return len(segments) >= 2 and all(WORDLIKE_SEGMENT_RE.fullmatch(seg) for seg in segments)


def placeholder_only(value: str) -> bool:
    """Every word of the value is a placeholder word (your_api_key_here, CHANGEME, YOUR-API-KEY-HERE-V2, xxxxxxxx).
    Whole-value on purpose: `correct_horse_here_staple` contains `here` but is a passphrase, so it is not exempt."""
    segments = [seg.lower() for seg in SEGMENT_SPLIT_RE.split(value) if seg]
    if not segments:
        return False

    def is_word(seg: str) -> bool:
        return seg in PLACEHOLDER_SEGMENTS or bool(PLACEHOLDER_MASK_RE.fullmatch(seg))

    # at least one real placeholder word (a purely numeric value is a PIN or a numeric key, not a placeholder)
    return any(is_word(seg) for seg in segments) and all(
        is_word(seg) or PLACEHOLDER_NUMBERLIKE_RE.fullmatch(seg) for seg in segments)


def is_reference(value: str, quote: str) -> bool:
    """The WHOLE value is a variable reference, or references joined only by separators (`${A}-${B}`).

    A literal fallback or literal text is never exempted: `${KEY:-Zx9...}` and `${PREFIX}-Zx9...` are scanned as
    values. Inside single quotes nothing expands, so only `<placeholder>` is a reference there."""
    if quote == "'" or LITERAL_BODY.get():  # single quotes, a quoted heredoc or @'...'@: nothing expands
        return bool(ANGLE_RE.fullmatch(value))
    pos, found = 0, False
    for m in REF_TOKEN_RE.finditer(value):
        fallback, command = m.group(2), m.group(4)
        if fallback is not None and value[m.start(2) - 1] == "?":
            fallback = None  # `${VAR:?message}`: the shell prints it and exits, it is never the value
        if SECRET_SHAPED_NAME_RE.search(m.group(1) or m.group(3) or ""):
            return False  # `$R7m2v9Qx2P8Ws5Cu`: a password that starts with `$`, not a variable anyone names
        if fallback and not (placeholder_only(fallback) or is_reference(fallback, quote)):
            return False
        if command is not None and not (placeholder_only(command) or re.fullmatch(r"[a-z][a-z0-9_\-]*", command)):
            return False
        if not REF_SEPARATORS_RE.fullmatch(value[pos:m.start()]):
            return False
        pos, found = m.end(), True
    return found and bool(REF_SEPARATORS_RE.fullmatch(value[pos:]))


def non_secret_literal(value: str) -> bool:
    """A public URL (no user:password@) or a path with directories and a file extension, as long as nothing inside it
    looks like a token (a 16+ character run with letters and digits, or a key/token/secret/password query parameter).
    The host of a URL is a name (`productioncluster2026.example.com`), so only its path and query are inspected for token
    shapes. A path must be lowercase directories plus an extension and a URL's path must not hold a token split by
    slashes, so a slash-bearing secret (`wJalr.../K7MD.../bPxR...`) is not mistaken for either."""
    if URL_RE.fullmatch(value):
        rest = value.split("://", 1)[1]
        tail = rest[len(re.split(r"[/?#]", rest, maxsplit=1)[0]):]  # everything after the host
        return not (SECRET_SHAPED_SLASHY_RE.search(tail) or SECRET_SHAPED_RUN_RE.search(tail)
                    or CREDENTIAL_PARAM_RE.search(value))
    if PATH_RE.fullmatch(value):
        return not (SECRET_SHAPED_RUN_RE.search(value) or CREDENTIAL_PARAM_RE.search(value))
    return False


RESOURCE_REF_RE = re.compile(
    r"(?i)(?:arn:[a-z0-9-]+:|(?:op|vault|ssm|aws-ssm|awssm|gcpsm|azurekv|secret|ref\+[a-z]+|file|env|keyring)://"
    r"|projects/[^/\s]+/secrets/|vault:|ssm:|secretsmanager:)\S*")


# a PowerShell scoped variable or environment lookup: $env:DATABASE_PASSWORD, $script:Token, ${env:API_KEY}
POWERSHELL_REF_RE = re.compile(r"\$(?:\{(?:env|script|global|local|using|private):[A-Za-z_]\w*\}"
                               r"|(?:env|script|global|local|using|private):[A-Za-z_]\w*)", re.I)
# an unquoted PowerShell member or index lookup ($config.DatabasePassword, $cred.Password, $cfg['ApiKey']) whose member
# names are plain words: `$My.Str0ngPassw0rd` is a variable plus literal text in bash, so it stays a candidate
# the unquoted value read for `$X = [Environment]::GetEnvironmentVariable('NAME')` stops at the quote: the call itself
PS_ENV_CALL_RE = re.compile(r"\[(?:System\.)?Environment\]::GetEnvironmentVariable\(", re.I)
POWERSHELL_FILE_RE = re.compile(r"\.ps(?:m|d)?1$", re.I)
IN_POWERSHELL = contextvars.ContextVar("in_powershell", default=False)  # set by secret_name for a .ps1/.psm1/.psd1 line
PS_ASSIGNMENT = contextvars.ContextVar("ps_assignment", default=False)  # the name being judged carries a `$` sigil
LITERAL_BODY = contextvars.ContextVar("literal_body", default=False)  # inside a quoted heredoc or @'...'@ here-string
# a quoted heredoc opener (`<<'EOF'`, `<<"EOF"`, `<<\EOF`, `<<-'EOF'`): its body never expands; an unquoted one does
HEREDOC_WORD_RE = re.compile(r"""(?<!<)<<(?!<)(-?)[ \t]*((?:[^\s'"\\<>|;&()]|'[^'\n]*'|"[^"\n]*"|\\.)+)""")
# right before a name: `$` or a scoped `$script:` / `$global:` / `$local:` / `$private:` / `$using:` prefix
PS_SIGIL_RE = re.compile(r"\$(?:(?:script|global|local|private|using):)?$", re.I)
PS_HERE_START_RE = re.compile(r"@['\"]\s*$")  # a here-string opens at the end of a line
PS_HERE_END_RE = re.compile(r"\s*['\"]@")  # and closes at the start of one
POWERSHELL_MEMBER_RE = re.compile(r"\$[A-Za-z_]\w*(?:\.[A-Za-z_]\w*"
                                  r"|\[(?:'[A-Za-z_][A-Za-z0-9_ ]{0,60}'|\"[A-Za-z_][A-Za-z0-9_ ]{0,60}\"|\d{1,6})\]){1,8}")


def exempt_value(value: str, quote: str, code: bool = False) -> bool:
    """Not a credential: a reference, a pure placeholder, a clean URL/path, or (UNQUOTED and in an EXPRESSION file only:
    source or Terraform) a CONSTANT_NAME or member path. A quoted value is a string literal, and a bare right-hand side
    in a `.env`, shell, YAML or INI file is a literal too, so `NAME_KEY=CORRECT_HORSE_BATTERY_STAPLE` and
    `NAME_KEY=correct.horse.battery.staple` there are candidates."""
    return (is_reference(value, quote) or placeholder_only(value) or non_secret_literal(value)
            or (quote != "'" and not LITERAL_BODY.get() and bool(POWERSHELL_REF_RE.fullmatch(value)))  # nor literal bodies
            or (not quote and bool(PS_ENV_CALL_RE.fullmatch(value)))  # [Environment]::GetEnvironmentVariable('X')
            # a member lookup evaluates only in PowerShell: `$My.WinterPassword2026` in YAML or bash is literal text
            # only a real `$NAME = $x.Member` statement: `NAME=$x.Member` in a here-string is text written to a file
            or (not quote and IN_POWERSHELL.get() and PS_ASSIGNMENT.get() and bool(POWERSHELL_MEMBER_RE.fullmatch(value)))
            or (bool(RESOURCE_REF_RE.fullmatch(value)) and not embedded_credential(value))
            or (code and not quote and bool(SCREAMING_RE.fullmatch(value) or member_path_like(value))))


FARG = r"""(?:[A-Za-z0-9_.\-]+|'[A-Za-z0-9_.\-]*'|"[A-Za-z0-9_.\-]*")"""  # a name, number or short quoted key inside {...}
FNAME = r"[A-Za-z0-9_.\-]+"
FSTRING_REF_RE = re.compile(
    r"(?:[\-_.:/@]*\{[A-Za-z_][A-Za-z0-9_.]*"
    r"(?:\[" + FARG + r"\]|\((?:" + FARG + r"(?:," + FNAME + r")*)?\))*"
    r"(?:![rsa])?(?::[A-Za-z0-9_.\-<>^=+,#%]*)?\})+[\-_.:/@]*")
URL_USER_RE = re.compile(r"(?<![A-Za-z0-9+.\-])[A-Za-z][A-Za-z0-9+.\-]*://([^/@\s:]*):")
URL_PASSWORD_LIMIT = 600


def url_passwords(text: str):
    """Every reading of a `scheme://user:password@host` URL's password: (user, password, host). From the `:` the scan
    runs to whitespace, `/`, `?` or `#` outside `{...}` braces (or a line end, or 600 characters), and each `@` it
    passes ends one candidate, so a password holding `@`, `{` or a quote, or an interpolation holding `@`, is read
    every way it could be; the caller flags the URL if any reading is a literal. "Outside braces" is judged two ways,
    counting every brace and counting only braces outside quotes inside a group (`{getenv('X', 'a}b') }`), and the
    scan stops only where both say so: reading too far only adds candidates, stopping early loses one. Linear: one
    bounded pass per URL."""
    for m in URL_USER_RE.finditer(text):
        start, raw, depth, quote, escaped = m.end(), 0, 0, "", False
        for i in range(start, min(len(text), start + URL_PASSWORD_LIMIT)):
            ch = text[i]
            if ch == "\n" or (raw == depth == 0 and (ch.isspace() or ch in "/?#")):
                break
            if ch == "{":
                raw += 1
            elif ch == "}":
                raw = max(0, raw - 1)
            if escaped:
                escaped = False
            elif quote:
                escaped, quote = ch == "\\", "" if ch == quote else quote
            elif depth and ch in "'\"`":
                quote = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth = max(0, depth - 1)
            if ch == "@" and i > start:
                yield m.group(1), text[start:i], URL_HOST_RE.match(text, i + 1).group()


# a JS template lookup: ${process.env.DB_PASSWORD}, ${config["db"].password}; a `??` / `||` fallback is not one
JS_MEMBER_REF_RE = re.compile(r"""\$\{[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*|\[(?:'[^'\n]*'|"[^"\n]*"|\d+)\])*\}""")
GENERIC_PARAMS = frozenset("key token auth sig signature".split())  # too common to be a credential on length alone
CREDENTIAL_PREFIX_WORDS = frozenset((
    "secret private access api auth authorization client password passwd pwd credential credentials bearer jwt session signing "
    "encryption master admin license").split())


LOOKUP_CALLS = frozenset((
    "getenv get getsecret getparameter getparam read readsecret lookup param setting config env var variable fetch load "
    "getint getbool getboolean getfloat pop getattr getitem getconfig getsetting getoption getvalue getvar getenvvar "
    "readconfig readenv loadconfig").split())  # compared lowercase, without underscores
LOOKUP_VERBS = ("get", "read", "load", "fetch", "lookup", "find", "resolve")
LOOKUP_NOUNS = frozenset((
    "string str int integer long float double decimal bool boolean list dict map json yaml bytes text value values setting settings "
    "config configuration option options param params parameter parameters var vars variable variables env envvar environment "
    "secret secrets property properties prop attr attribute item entry key keys flag feature configvalue settingvalue "
    "environmentvariable secretvalue password passwords").split())
KEYRING_GETTER_RE = re.compile(
    r"(?i)(?:^|\.)_*(?:keyring|keychain|credential_?store|cred_?store)\.(?:get_?credentials?|get_?password)$")  # known stores


def is_lookup_call(callee: str) -> bool:
    """A call whose quoted argument is a lookup key: a known lookup (`getenv`, `config`, `param`...) or a lookup verb
    (get / read / load / fetch / lookup / find / resolve) followed by a getter noun (`get_string`, `getLong`,
    `load_setting`). `get_hashed_password('...')` consumes a value, so it is not one."""
    if KEYRING_GETTER_RE.search(callee):
        return True
    name = callee.rsplit(".", 1)[-1].replace("_", "").lower()
    return name in LOOKUP_CALLS or any(name.startswith(verb) and name[len(verb):] in LOOKUP_NOUNS for verb in LOOKUP_VERBS)


FSTRING_SIMPLE_REF_RE = re.compile(  # {name}, {a.b}, {a[0]}, {a!r}, {a:>10}: an interpolation that cannot hide a literal
    r"\{[A-Za-z_][A-Za-z0-9_.]*(?:\[[A-Za-z0-9_.\-]+\])*(?:![rsa])?(?::[A-Za-z0-9_.\-<>^=+,#%]*)?\}")
ROLE_WORDS = frozenset((
    "user users admin administrator service svc app application db database readonly readwrite read write reader writer owner "
    "root postgres mysql redis mongo api bot ci cd prod production dev development stage staging test testing qa backup replica "
    "primary account acct system sys etl batch worker job cron monitor metrics reporting analytics migration migrations deploy "
    "deployer operator ops sre support ro rw usr adm dba bi dw ml").split())


STRONG_ROLE_ABBREVIATIONS = frozenset("ro rw svc dba adm usr ops sre".split())  # unambiguous service-role abbreviations


ROLE_ALIASES = {  # abbreviations and full spellings of one role signal count once
    "adm": "admin", "administrator": "admin", "svc": "service", "usr": "user", "users": "user", "application": "app",
    "db": "database", "ro": "readonly", "rw": "readwrite", "prod": "production", "dev": "development", "stage": "staging",
    "acct": "account", "sys": "system"}


def plain_username(user: str) -> bool:
    """A userinfo username that is a role name, not a credential: empty, or an identifier of at most 40 characters that is
    not credential-shaped and either has fewer than four words (`svc-account-readonly`) or is MORE than half role words
    written as they are (`my_application_readonly_user`: 3 of 4), spanning at least two DISTINCT role signals (aliases such
    as admin / adm and service / svc count once) and corroborated by a full (4+ letter) role word or two distinct strong
    abbreviations. `correct_admin_admin_admin`, `correct_admin_adm_staple_admin` and `correct_ro_ro_ro` are kept."""
    if not user:
        return True
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.\-]{0,39}", user) or SECRET_SHAPED_RUN_RE.search(user):
        return False
    words = re.split(r"[_.\-]", user.lower())
    if len(words) < 4:
        return True
    signals = [ROLE_ALIASES.get(word, word) for word in words if word in ROLE_WORDS]
    if len(signals) * 2 <= len(words) or len(set(signals)) < 2:
        return False
    return (any(len(word) >= 4 and word in ROLE_WORDS for word in words)
            or len({word for word in words if word in STRONG_ROLE_ABBREVIATIONS}) >= 2)  # no two share a signal


def interpolation_free(value: str) -> str:
    """An f-string with its simple `{name}` interpolations replaced by `x` (a reference, not a literal), and a userinfo
    whose password was one dropped when the username is a plain name, so `https://user:{db.pw}@host/db` is judged as
    `https://host/db` but a literal credential used as the username is kept (and flagged)."""
    def drop(m):
        user = m.group(2)
        plain = plain_username(user)
        return m.group(1) if plain else m.group(0)

    return re.sub(r"(://)([^/@\s:]*):x@", drop, FSTRING_SIMPLE_REF_RE.sub("x", value))


FSTRING_CALL_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_.]*)\(\s*['\"]")  # a call with a quoted first argument inside {...}


def is_fstring_reference(value: str) -> bool:
    """`f"{settings.API_KEY}"`, `f"{settings['API_KEY']}"`, `f"{get_key()}"`, `f"{a.b}-{c}"`: the WHOLE f-string is
    interpolations (names, dotted paths, simple index or call suffixes) joined by separators. Text outside the braces,
    or a string literal inside them (`f"{'A1!x'}"`), is not a reference and is scanned as a value."""
    if not FSTRING_REF_RE.fullmatch(value):
        return False
    # a quoted argument is a lookup key only for a lookup: `{ApiKey('A1...')}` and `{str('A1...')}` hand over the value
    return all(is_lookup_call(m.group(1)) for m in FSTRING_CALL_RE.finditer(value))


def embedded_credential(value: str, fstring: bool = False) -> bool:
    """A credential inside the value of a metadata-named setting (`API_KEY_URL=https://x/cb?client_secret=...`,
    `TOKEN_ENDPOINT=https://user:password@host`): the name says the setting is about a credential, the value may not be.
    A generic parameter name (`key`, `token`, `auth`, `sig`, with no credential-bearing prefix: `secret_key` and
    `client_key` are explicit) needs a token-shaped value, not just eight characters (`?key=overview` is a search term)."""
    for m in CREDENTIAL_PARAM_RE.finditer(value):
        secret = m.group("v")
        if (is_reference(secret, '"') or placeholder_only(secret) or (fstring and is_fstring_reference(secret))
                or JS_MEMBER_REF_RE.fullmatch(secret) or DOC_PLACEHOLDER_RE.fullmatch(secret)):
            continue
        prefix_words = re.split(r"[_.\-]+", value[m.start() + 1:m.start("n")].lower())
        generic = m.group("n").lower() in GENERIC_PARAMS and not any(word in CREDENTIAL_PREFIX_WORDS for word in prefix_words)
        if generic and not (SECRET_SHAPED_RUN_RE.search(secret) or len(secret) >= 24):
            continue
        return True
    for _, secret, _ in url_passwords(value):
        if not (is_reference(secret, '"') or placeholder_only(secret) or (fstring and is_fstring_reference(secret))
                or JS_MEMBER_REF_RE.fullmatch(secret)):
            return True
    return False


# a documentation placeholder for a query value: YOUR_ACCESS_TOKEN, your-api-key, <token>, {{TOKEN}}
DOC_PLACEHOLDER_RE = re.compile(r"(?i)(?:your|my|insert|replace)[_\-][A-Za-z_\-]{1,60}|<[A-Za-z_\- ]{1,60}>|\{\{\s*[A-Za-z_.]{1,60}\s*\}\}")
# what may trail a query value without being part of it: closing quotes and brackets, sentence punctuation
QUERY_VALUE_TRAIL = "\"'`)>]}.,;:!?"
CLOSERS = {")": "(", ">": "<", "]": "[", "}": "{"}


def cut_query_value(value: str) -> str:
    """The value up to the first `"`, backtick or angle bracket outside a `{...}` / `[...]` group: characters RFC 3986
    keeps out of a URL, so what surrounds it in source or HTML (`...=YOUR_TOKEN">Export</a>`). An apostrophe is a legal
    URL character and stays (`password=R7m2'v9Qx2`); `{settings['TOKEN']}` keeps its quotes."""
    depth = 0
    for i, ch in enumerate(value):
        if ch in "{[":
            depth += 1
        elif ch in "}]":
            depth = max(0, depth - 1)
        elif depth == 0 and ch in "\"`<>":
            return value[:i]
    return value


# a value that a single-quoted source literal closes: an apostrophe followed by source punctuation or nothing, so
# `YOUR_TOKEN').json()` may be judged as `YOUR_TOKEN` for the exemption (never for detection: R7m2'v9Qx2 stays whole)
APOSTROPHE_END_RE = re.compile(r"([^']*)'(?:[)\]},;+.:]|$)")


QUOTED_SCHEME_RE = re.compile(r"'[A-Za-z][A-Za-z0-9+.\-]*://")


def closes_single_quoted_url(line: str, apostrophe: int) -> bool:
    """Whether the apostrophe at `apostrophe` closes a single-quoted literal holding a URL: an odd number of apostrophes
    from the latest `'scheme://` up to it (`get('https://x/?' + q + '&access_token=YOUR_TOKEN')` too). In a curl
    argument in double quotes no apostrophe opens the URL, so an apostrophe in its password belongs to the password."""
    opener = None
    for opener in QUOTED_SCHEME_RE.finditer(line, 0, apostrophe):
        pass
    return opener is not None and line.count("'", opener.start(), apostrophe) % 2 == 1


def explicit_reference(value: str) -> bool:
    """A lookup or documentation placeholder, never a literal: `${X}`, `{settings['X']}`, `${cfg.x}`, `YOUR_TOKEN`."""
    return bool(is_reference(value, '"') or placeholder_only(value) or is_fstring_reference(value)
                or FSTRING_SIMPLE_REF_RE.fullmatch(value) or JS_MEMBER_REF_RE.fullmatch(value)
                or DOC_PLACEHOLDER_RE.fullmatch(value))


def trim_query_value(value: str) -> str:
    """`{settings['TOKEN']}"` -> `{settings['TOKEN']}`, `YOUR_TOKEN.` -> `YOUR_TOKEN`, `<token>).` -> `<token>`: a closer
    is trimmed only while the value has no opener left for it, so an interpolation or `<placeholder>` stays whole."""
    end = len(value)
    opened = {c: value.count(o) for c, o in CLOSERS.items()}  # trimming never removes an opener: counted once
    closed = {c: value.count(c) for c in CLOSERS}
    while end and value[end - 1] in QUERY_VALUE_TRAIL:
        closer = value[end - 1]
        if closer in CLOSERS:
            if opened[closer] >= closed[closer]:
                break
            closed[closer] -= 1
        end -= 1
    return value[:end]


class UrlQueryCredential:
    """A credential query parameter (`?access_token=...`, `&client_secret=...`) anywhere after a `://` on a line, as
    written and percent-decoded (`access%5Ftoken`), whatever the line assigns it to. There is no URL extraction to end
    early: `$(hostname)`, `[2001:db8::1]` or `{{TENANT}}` before the parameter can't hide it. Each value is judged without
    trailing quotes, brackets or sentence punctuation, by `embedded_credential`'s reference, placeholder and generic-name
    rules."""
    def search(self, text: str):
        # decoded too (`access%5Ftoken`), but an encoded apostrophe (`O%27Brien`) decodes to a marker, never to a quote
        # decoded too (`pass%77ord`), but an encoded apostrophe or structural character (`%26` & `%23` # `%3D` =
        # `%3F` ? or whitespace) decodes to a marker, so `R7m2%26v9...` stays one value and `O%27Brien` adds no quote
        opaque = re.sub(r"%(?:27|26|23|3[dD]|3[fF]|2[bB]|20|09|0[aAdD])", "\x00", text)
        for line in dict.fromkeys((text, urllib.parse.unquote(opaque))):
            first = line.find("://")
            if first < 0:
                continue
            for m in CREDENTIAL_PARAM_RE.finditer(line, first):
                value = cut_query_value(m.group("v"))
                # trimming only helps recognise a reference; detection judges the value with its own punctuation
                quoted = APOSTROPHE_END_RE.match(value)
                if quoted and not closes_single_quoted_url(line, m.start("v") + len(quoted.group(1))):
                    quoted = None
                if any(explicit_reference(v) or explicit_reference(trim_query_value(v))
                       for v in (value, quoted.group(1) if quoted else value)):
                    continue
                if len(value) >= 8 and embedded_credential(line[m.start():m.start("v")] + value, fstring=True):
                    return m
        return None


METADATA_KWARGS = frozenset((
    "name username user login description desc label title id type kind url uri host hostname endpoint path file filename "
    "region scope audience issuer domain email account namespace version comment note tag tags source").split())
REGEX_CALL_RE = re.compile(r"(?:compile|RegExp|Regex|Pattern|regex)\(\s*[rRbBuUfF]{0,2}$")
OPERATOR_BEFORE_RE = re.compile(r"(?:[,=|?:+(\[]|(?:^|[^A-Za-z0-9_])(?:or|and|else))$")  # what precedes a value in an expression
# `SecretStr(`, `pydantic.SecretStr(`, `Password(`, `ConvertTo-SecureString(`: the argument IS the value, not a lookup key
# (`get_secret(` and `getSecret(` are lookups: the character before `secret` must not be a letter, digit or underscore)
VALUE_CONSTRUCTOR_RE = re.compile(
    r"(?i)(?:^|[^A-Za-z0-9_])(?:secret\w*|secure\w*|password\w*|passphrase\w*|credential\w*|api_?key|token\w*|bearer\w*)\s*\($")
ADJACENT_RE = re.compile(r"\s*(?:\+\s*)?[rRbBuUfF]{0,2}(?=[\"'])")  # `"a" "b"` (implicit concatenation) and `"a" + "b"`


def adjacent_literals(text: str, pos: int, end: int, limit: int = 20):
    """(text of the string literals that directly follow `pos`, position after the last one). `"A1!correct-"
    "horse-battery-staple"` and `"a" + "b"` are ONE value at run time. A fragment with whitespace ends the chain."""
    joined = ""
    for _ in range(limit):
        m = ADJACENT_RE.match(text, pos)
        if not m or m.end() >= end:
            break
        quote, j = text[m.end()], m.end() + 1
        while j < end and text[j] != quote:
            j += 2 if text[j] == "\\" else 1
        fragment = text[m.end() + 1:j]
        if j >= end or re.search(r"\s", fragment):  # unclosed, or prose: not another piece of the same value
            break
        joined, pos = joined + fragment, j + 1
    return joined, pos


def escape_modes(text: str) -> tuple:
    """How to read backslashes in triple-quoted literals: as escapes (Python, Swift, Java) and, only when the text has a
    triple quote at all, as plain characters too (Kotlin and Scala raw strings)."""
    return (True, False) if ('"""' in text or "'''" in text) else (True,)


def nested_literals(text: str, pos: int, limit: int = 512, callees: bool = False, escapes: bool = True):
    """(literal, delimiter, is_fstring, mode) for each quoted literal in the expression that starts at `pos`, up to the
    end of the line or the first comma, semicolon or closing bracket at nesting depth 0 (so call arguments count but a
    sibling field of an object literal does not). Triple-quoted literals and adjacent literals are joined. `mode` is where
    the literal sits: "value" (any argument of a value constructor such as `SecretStr(`, keyword arguments included),
    "key" (the first argument of another call, or an index: usually a lookup key) or "default" (after `,` `=` `|` `?` `:`
    `+` or `or`/`and`/`else`: a fallback). A literal handed to a regex constructor is a pattern, and one that follows none
    of those is not a value. With `callees=True` a fifth item names the call a "key" literal is the first argument of."""
    end = min(len(text), pos + limit)
    window = text[pos:end]
    if '"' not in window and "'" not in window and "`" not in window:
        return  # no literal to find: the common case, and it keeps a long line of assignments cheap
    stack, i = [], pos  # one entry per open bracket: is it a value-constructor call?
    while i < end:
        ch = text[i]
        if ch == "\n":
            break
        if ch in "([{":
            if ch == "(":
                called = re.search(r"([A-Za-z_][A-Za-z0-9_.]*)\s*$", text[max(pos, i - 60):i])
                stack.append((bool(VALUE_CONSTRUCTOR_RE.search(text[max(pos, i - 40):i + 1])), called.group(1) if called else ""))
            else:
                stack.append((False, None))
        elif ch in ")]}":
            if not stack:
                break
            stack.pop()
        elif ch in ",;" and not stack:
            break
        elif ch in "\"'`":
            if text.startswith(ch * 3, i):  # a triple-quoted literal
                start, j = i + 3, i + 3
                while j < end and not text.startswith(ch * 3, j):
                    j += 2 if (escapes and text[j] == "\\") else 1  # Kotlin / Scala raw strings have no escapes
                j = min(j, end)
                close = min(j + 3, end)
            else:
                start, j = i + 1, i + 1
                while j < end and text[j] != ch:
                    j += 2 if text[j] == "\\" else 1
                close = j + 1
            extra, after = adjacent_literals(text, close, end)
            before = text[max(pos, i - 40):i]
            if not REGEX_CALL_RE.search(before):
                prefix = re.search(r"[rRbBuUfF]{0,2}$", before)
                head = before[:prefix.start()].rstrip()
                mode, callee = None, None
                if not head and i - len(prefix.group()) <= pos:  # the literal (f"...", r"...") starts the expression
                    mode = "value"
                elif OPERATOR_BEFORE_RE.search(head):
                    kwarg = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\s*=$", head)
                    if kwarg and kwarg.group(1).lower() in METADATA_KWARGS:
                        mode = "metadata"  # `Credential(name="billing-service-api-key", ...)`: a label, not the value
                    elif stack and stack[-1][0]:
                        mode = "value"
                    elif head.endswith("("):
                        mode = "key"
                        called = re.search(r"([A-Za-z_][A-Za-z0-9_.]*)\($", head)
                        callee = called.group(1) if called else ""
                    else:
                        mode = "key" if head.endswith("[") else "default"
                if mode:
                    if callee is None and stack:
                        callee = stack[-1][1]  # the call this literal is an argument of
                    item = (text[start:j] + extra, ch, "f" in prefix.group().lower(), mode)
                    yield item + (callee,) if callees else item
            i = after - 1
        i += 1


def fstring_expressions(value: str, escapes: bool = True):
    """The expression inside each top-level `{...}` of an f-string body, with nested braces balanced, braces inside quoted
    (single, double or triple-quoted) strings ignored (`{os.getenv('K}', f'{x}')}`), and `{{` / `}}` escapes skipped.
    `escapes=False` reads a backslash inside a quoted string as a plain character (Kotlin / Scala raw strings)."""
    depth, start, quote, i, found = 0, 0, None, 0, []
    while i < len(value):
        ch = value[i]
        if depth == 0:
            if value[i:i + 2] in ("{{", "}}"):
                i += 2
                continue
            if ch == "{":
                depth, start = 1, i + 1
        elif quote:
            if ch == "\\" and escapes:
                i += 1
            elif value.startswith(quote, i):
                i += len(quote) - 1
                quote = None
        elif ch in "\"'":
            quote = ch * 3 if value.startswith(ch * 3, i) else ch
            i += len(quote) - 1
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                found.append(value[start:i])
        i += 1
    return found


PATH_STRONG_WORDS = frozenset((
    "path paths pathlib file files dir dirs directory folder open shutil fs glob copyfile copytree mkdir makedirs listdir abspath "
    "realpath relpath expanduser normpath").split())
PATH_AMBIGUOUS_OPS = frozenset((  # also collection methods; numbered filesystem APIs are listed by name (copy2, _stat64)
    "copy copy2 move rename remove unlink exists stat stat64 lstat64 chmod join resolve "
    # the whole documented MSVC _stat / _wstat family, hybrid widths included
    "stat32 stati64 stat32i64 stat64i32 wstat wstat32 wstat64 wstati64 wstat32i64 wstat64i32").split())
FS_RECEIVER_WORDS = frozenset("os nio io shutil fs filesystem".split())
# operations whose LATER arguments are paths too (shutil.copy(src, dst), Paths.get(a, b), os.path.join(a, b)), not a passphrase
PATH_ARG_LAST_WORDS = frozenset(
    "copy copy2 copyfile copytree move rename remove unlink join of get resolve symlink link relativize".split())


def callee_words(callee: str) -> list:
    """The lowercase components of a callee: dotted, snake_case, camelCase and acronym-bounded (`loadPEMFile` is load, pem, file).
    Digits are kept: `resolve2` is not `resolve` (numbered operations such as `copy2` are listed by name)."""
    spelled = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", "_", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", callee))
    return [word for word in re.split(r"[._]+", spelled.lower()) if word]


def is_path_call(callee: str) -> bool:
    """A filesystem call (`Path.of`, `os.path.join`, `shutil.copy`, `Files.readString`, `loadPEMFile`, `File`, `open`): its
    callee has a path / file / directory word as a COMPLETE component, so `profile.encrypt` has none. An ambiguous operation
    (`remove`, `join`, `resolve`, `copy`, `move`...) counts when it is bare (`remove(...)`) or its receiver is a filesystem
    module (`os.remove`, `filesystem.resolve`), not for `credentials.remove(...)`."""
    words = callee_words(callee)
    if any(word in PATH_STRONG_WORDS for word in words):
        return True
    if not any(word in PATH_AMBIGUOUS_OPS for word in words):
        return False
    return len(words) == 1 or any(word in FS_RECEIVER_WORDS for word in words)


def takes_path_arguments(callee: str) -> bool:
    """A filesystem call whose later arguments are paths as well: it ends in a path operation (`shutil.copy`, `Paths.get`,
    `os.path.join`), unlike `ssh.openPrivateKey(path, passphrase)`."""
    return is_path_call(callee) and callee_words(callee)[-1] in PATH_ARG_LAST_WORDS


def secret_shaped_literal(value: str, delimiter: str, fstring: bool, mode: str = "default", callee: str | None = None) -> bool:
    """A literal inside a source expression that looks like a credential: 12+ characters without whitespace, not a
    reference / placeholder / public URL. In a value constructor (`SecretStr("...")`) or joined from adjacent literals
    it is judged like a top-level quoted value (anything else counts, even plain words). Elsewhere an `ENV_VAR_NAME` is
    a name too, and a fallback needs a digit or punctuation (so `"X-Api-Key-Header"` and `"service_api_key"` are names,
    `"A1!correct-horse"` is a value). The first argument of another call is usually a lookup key
    (`getenv("KEY")`, `get_secret("projects/p-1/secrets/k")`), so there only an unmistakably secret-like value counts:
    punctuation beyond `_-./:@`, or a 16+ character mix of upper, lower and digits. A fallback of plain lowercase words
    is not caught."""
    if mode == "metadata":  # a label is not a value, but a URL in it may carry one
        return embedded_credential(value, fstring)
    if fstring:
        if is_fstring_reference(value):
            return False
        for escapes in escape_modes(value):  # triple-quoted escapes differ by language: read the f-string both ways
            for expression in fstring_expressions(value, escapes):  # an interpolation can hide a literal: {str( 'A1...' )}
                for text, delimiter, is_f, mode, callee in nested_literals(expression, 0, callees=True, escapes=escapes):
                    if mode == "key" and callee and not is_lookup_call(callee):
                        mode = "value"  # the first argument of a call that is not a known lookup is the value itself
                    if secret_shaped_literal(text, delimiter, is_f, mode, callee):
                        return True
        value = interpolation_free(value)  # simple interpolations are references; what is left is judged
    if len(value) < 12 or re.search(r"\s", value):
        return False
    quote = "'" if delimiter == "'" else '"'
    reference = ((fstring and is_fstring_reference(value)) or is_reference(value, quote) or placeholder_only(value)
                 or non_secret_literal(value))
    if mode == "value":
        return not reference
    if reference or SCREAMING_RE.fullmatch(value):
        return False
    if WINDOWS_PATH_RE.fullmatch(value) and (
            (mode == "key" and (callee is None or is_lookup_call(callee) or is_path_call(callee)))
            or (mode == "default" and bool(callee) and takes_path_arguments(callee))):
        return False  # a path argument of a path / file call (Path.of, shutil.copy(src, dst)), never a fallback or a hashed value
    if mode == "key":
        return bool(re.search(r"[^A-Za-z0-9_\-./:@]", value)
                    or (len(value) >= 16 and re.search(r"[A-Z]", value) and re.search(r"[a-z]", value)
                        and re.search(r"[0-9]", value)))
    return bool(re.search(r"[0-9]", value) or re.search(r"[^A-Za-z0-9_\-.]", value))


_PATH = r"[A-Za-z0-9_.\-\\/+@~#]*"  # path characters (a quoted value may hold a #)
WORKDIR_VALUE_RE = re.compile(  # a path or batch variable, then a path only after a separator: what PWD / OLDPWD hold in a shell
    r"(?:/" + _PATH + r"|~(?:/" + _PATH + r")?|\.{1,2}(?:/" + _PATH + r")?"
    + r"|%[A-Za-z_][A-Za-z0-9_]*%(?:[\\/]" + _PATH + r")?|%~(?:dp|pd|p)[0-9]" + _PATH
    + r"|%~[a-z]*[0-9](?:[\\/]" + _PATH + r")?|[A-Za-z]:[\\/]" + _PATH + r"|\\\\" + _PATH + r")")
# a regex literal (`/^[a-z0-9]{20}$/`), not a Groovy slashy string
DESCRIPTOR_WORDS = frozenset((
    "FIELD NAME KEY HEADER ATTR ATTRIBUTE PARAM PARAMETER PROPERTY PROP LABEL COLUMN CLAIM SCOPE TYPE ID IDENTIFIER SLOT PATH ALIAS REF REFERENCE TAG SYMBOL").split())


def descriptor_name(name: str) -> bool:
    """A variable named like a descriptor (`TOKEN_KEY`, `secret_field`, `AUTH_HEADER`): its value may be the NAME of a
    credential field (`"access_token"`) rather than a credential. `DATABASE_PASSWORD` is not one."""
    return re.split(r"[_.\-]", name.upper())[-1] in DESCRIPTOR_WORDS
WINDOWS_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\)[A-Za-z0-9_.\-\\/+@~#$ ]*")
_ALT = r"(?:[a-z][a-z0-9_]*|[A-Z][A-Z0-9_]*|[A-Z][a-z]+|[a-z]{2,}(?:[A-Z][a-z]+|[A-Z]{2,})+)"  # one alternative of a keyword / token-name alternation
REGEX_LIKE_RE = re.compile(
    r"^\^.*\$$|\\[dDwWsSbB.]|\[[^\]]*\]|\(\?|^\(?" + _ALT + r"(?:\|" + _ALT + r")+\)?$|\{\d+(?:,\d*)?\}|\.[*+]")
# a value that merely NAMES a credential field (`token_key = "access_token"`), not a credential
CREDENTIAL_FIELD_RE = re.compile(
    r"(?i)(?:api[_-]?key|api[_-]?secret|access[_-]?token|refresh[_-]?token|id[_-]?token|session[_-]?token|auth[_-]?token"
    r"|client[_-]?secret|secret[_-]?key|private[_-]?key|x-api-key|password|passwd|passphrase|token|secret|bearer|authorization)")


class EnvAssignment:
    """A credential-named variable and its value, in the syntaxes config and source files use:

    - `NAME_KEY=value`, `NAME_KEY: value` (YAML/JSON, optional closing quote on the name), `export NAME_KEY=value`,
      anywhere on a line (after a path separator, a bare carriage return, `VAR=1 cmd`...)
    - a type annotation before the value in source files: `NAME_KEY: str = "..."`
    - a YAML block scalar, `NAME_KEY: |` (or `>`, `|-`...), whose value is on the next line
    - a Dockerfile `ENV NAME_KEY value` (the space-separated form)

    The name is upper-case, ends in KEY/SECRET/TOKEN/PASSWORD/PASSWD optionally followed by delimited words
    (DATABASE_PASSWORD_PROD), and is not a metadata name (`metadata_name`). A *quoted* value (single, double, backtick or
    triple quotes, an optional Python prefix r/b/u/f, backslash escapes, no whitespace inside) is a literal in any file
    type, so 12+ characters of any punctuation count. An *unquoted* value is a literal in config/env files (12+
    non-space characters) but an expression in source files, and prose when it starts on the next line (16+ of
    [A-Za-z0-9_-+/] containing a digit). `exempt_value` decides what is never a credential. The name is matched as one
    identifier run (a lookbehind starts one match per identifier) and its tail checked in code, and values are read up
    to 512 characters, so work stays linear on hostile input such as `A_KEY=A_KEY=...`."""
    RUN = re.compile(r"(?<![A-Za-z0-9_\-])(?<!\$\{)([A-Z][A-Z0-9_]*)['\"]?\s*(?:=|:(?=[\s'\"]))\s*")  # NAME=v  NAME: v  "NAME": v
    LOWER_RUN = re.compile(r"(?<![A-Za-z0-9_.\-?&#])(?<!\$\{)([A-Za-z][A-Za-z0-9_.\-]*)['\"]?\s*(?:=|:(?=[\s'\"]))\s*")  # password: v  db.pwd=v
    DOCKER_ENV = re.compile(r"(?<![A-Za-z0-9_\-])(?i:ENV)[ \t]+([A-Z][A-Z0-9_]*)[ \t]+")  # ENV NAME value
    ANNOTATION = re.compile(ANNOTATION_SRC)
    BLOCK_SCALAR = re.compile(BLOCK_INDICATOR)
    NEXT_LINE = re.compile(r"[ \t]*\n\s*")
    KEYWORD_TAIL = re.compile(r"(?:KEY|SECRET|TOKEN|PASSWORD|PASSWD|PWD|PASSPHRASE|(?<![A-Z0-9])PASS)(?:_[A-Z0-9]+)*$")
    QUOTED = re.compile(
        r"(?P<pfx>[rRbBuUfF]{1,2})?(?:(?P<q3>\"\"\"|''')(?P<v3>(?:[^\s\\]|\\.){0,512}?)(?P=q3)"
        r"|(?P<q>[\"'`])(?P<v>(?:[^\s\\]|\\.){0,512}?)(?P=q))")
    # Config and env files only: a quoted value may be a spaced passphrase (`"correct horse battery staple"`), every
    # word of it a plain word (no `$`, brackets or quotes, so `"$(cat f) x"` is not one) and the whole not prose. In
    # source files a quote can open one string and close another, so the quoted-assignment rule covers them instead.
    QUOTED_SPACED = re.compile(r"(?P<q>[\"'])(?P<v>[^\s\"'\\]+(?:[ \t][^\s\"'\\]+){1,15})(?P=q)")
    SPACED_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-+/=.!@#%^&*~]*")
    UNQUOTED = re.compile(r"[^\s'\";]{0,512}")  # `#` mid-value is data: PASSWORD=R7m2#v9Qx2 (bash, dotenv)
    UNQUOTED_CODE = re.compile(r"[^\s'\"#;]{0,512}")  # in source a `#` starts a comment: `X = DEFAULT_V2# note`
    SLASHY = re.compile(r"/([^\s/]{12,})/|\$/(\S{12,}?)/\$")  # Groovy slashy / dollar-slashy string literals
    STRICT = re.compile(r"(?=[A-Za-z0-9_\-+/]*[0-9])[A-Za-z0-9_\-+/]{16,}")

    def search(self, text: str, code: bool = False):
        for m in self.RUN.finditer(text):
            sigil = PS_ASSIGNMENT.set(bool(PS_SIGIL_RE.search(text, max(0, m.start(1) - 9), m.start(1))))
            try:
                if self._credential(text, m.group(1), m.end(), ":" in m.group(), "\n" in m.group(), code):
                    return m
            finally:
                PS_ASSIGNMENT.reset(sigil)
        for m in self.DOCKER_ENV.finditer(text):
            if self._credential(text, m.group(1), m.end(), False, False, False):
                return m
        for m in self.LOWER_RUN.finditer(text):  # a lowercase key: a literal in a config file, a quoted literal in source
            sigil = PS_ASSIGNMENT.set(bool(PS_SIGIL_RE.search(text, max(0, m.start(1) - 9), m.start(1))))
            try:
                if not m.group(1).isupper() and self._credential(text, m.group(1), m.end(), ":" in m.group(), "\n" in m.group(), code, True):
                    return m
            finally:
                PS_ASSIGNMENT.reset(sigil)
        return None

    def _credential(self, text: str, name: str, pos: int, colon: bool, joined: bool, code: bool, lower: bool = False) -> bool:
        tail = (AssignedCredential.NAME_END if lower else self.KEYWORD_TAIL).search(name[-200:])
        if not tail:
            return False
        metadata = metadata_name(tail.group())
        public_name = bool(PUBLIC_KEY_NAME_RE.search(name))
        if colon and code:  # `NAME_KEY: str = "value"`: the annotation is not the value
            annotation = self.ANNOTATION.match(text, pos)
            if annotation:
                pos = annotation.end()
        literal = fstring = False
        quoted = self.QUOTED.match(text, pos)
        if not quoted and not code and not metadata:
            spaced = self.QUOTED_SPACED.match(text, pos)
            words = spaced.group("v").split() if spaced else []
            if (spaced and all(self.SPACED_WORD.fullmatch(w) for w in words) and not prose_like(spaced.group("v"))
                    and not spaced_descriptor(name)):
                value = spaced.group("v")
                return len(value) >= 12 and not exempt_value(value, spaced.group("q"), code)
        slashy = self.SLASHY.match(text, pos) if code and not quoted else None
        if slashy and REGEX_LIKE_RE.search(slashy.group(1) or slashy.group(2)):
            slashy = None  # a regex literal, not a string
        if quoted:
            if quoted.group("q3"):
                value, delimiter = quoted.group("v3"), quoted.group("q3")
            else:
                value, delimiter = quoted.group("v"), quoted.group("q")
            quote = "'" if delimiter[0] == "'" else '"'  # double quotes and backticks expand `$VAR`, single quotes do not
            fstring = "f" in (quoted.group("pfx") or "").lower()
            literal = True
            if code and not quoted.group("q3"):  # `"A1!correct-" "horse-battery-staple"`: adjacent literals are one value
                value += adjacent_literals(text, quoted.end(), min(len(text), quoted.end() + 512))[0]
        elif slashy:
            value, quote, literal = slashy.group(1) or slashy.group(2), '"', True
        else:
            value, quote = (self.UNQUOTED_CODE if code else self.UNQUOTED).match(text, pos).group(), ""
            if colon and self.BLOCK_SCALAR.fullmatch(value):  # YAML `NAME_KEY: |` with the scalar on the next line
                following = self.NEXT_LINE.match(text, pos + len(value))
                if following:
                    value = (self.UNQUOTED_CODE if code else self.UNQUOTED).match(text, following.end()).group()
                    literal = True  # block scalar content is literal text
        if lower and code and not literal:  # an unquoted lowercase value in source is an expression
            return False
        if descriptor_name(name) and CREDENTIAL_FIELD_RE.fullmatch(value):  # `token_key = "access_token"`: a field name
            return False
        if name in ("PWD", "OLDPWD") and WORKDIR_VALUE_RE.fullmatch(value):  # the shell's working directory, not a password
            return False
        if public_name and public_key_value(value):  # JWT_PUBLIC_KEY = <SubjectPublicKeyInfo>: distributable
            return False
        if metadata:  # a setting about a credential: only a credential embedded in its value counts
            return embedded_credential(value, fstring) or (
                code and not literal and any(embedded_credential(lit[0], lit[2]) for lit in nested_literals(text, pos)))
        if code and not literal and any(secret_shaped_literal(*literal) for escapes in escape_modes(text[pos:pos + 512])
                                                 for literal in nested_literals(text, pos, callees=True, escapes=escapes)):
            return True  # `NAME_KEY = os.getenv("NAME_KEY", "fallback-literal")`
        if fstring and is_fstring_reference(value):
            return False
        if fstring:  # `{settings.X}` interpolations are references: judge what is left (`client_secret=x` is no credential)
            value = interpolation_free(value)
        if exempt_value(value, quote, code):
            return False
        if literal:
            return len(value) >= 12
        if code or joined:  # an expression in source, or prose wrapped after `NAME_KEY=`
            return self.STRICT.match(value) is not None
        if lower and ("(" in value or not re.search(r"[^A-Za-z_.\-]", value)):
            return False  # a lowercase key is weaker evidence than an ENV_NAME: a call, or plain words, are not enough
        return len(value) >= 12


ENV_ASSIGNMENT = EnvAssignment()


# Order matters: the first pattern that matches a line names it, so Anthropic keys (which the OpenAI pattern
# would also match) come first. Not covered: unquoted values in YAML/INI-style files (long identifiers would
# false-positive); `.env`-style `NAME_KEY=value` lines and quoted assignments are. The quoted-assignment
# pattern only accepts values made of letters, digits, _-+/=. and single spaces (passwords with other punctuation are not
# matched: widening it would flag URLs and paths). A spaced value that holds a common word (`PROSE_WORDS`: the, use,
# set...) or ends in sentence punctuation reads as prose and is not flagged, so `"use the force luke"` passes.
SECRET_PATTERNS = [
    ("Anthropic API key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}")),
    ("OpenAI API key", re.compile(r"(?<![A-Za-z0-9])sk-(?:proj-)?[A-Za-z0-9_\-]{32,}")),
    ("GitHub token", re.compile(r"(?<![A-Za-z0-9])(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,})")),
    ("AWS access key ID", re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Private key block", re.compile(r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY(?: BLOCK)?-----")),
    ("Slack token", re.compile(r"(?<![A-Za-z0-9])(?:xox[abprs]-|xapp-|xoxe(?:\.xox[bp])?-)[A-Za-z0-9-]{10,}")),
    ("Google API key", re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_\-]{35}\b")),
    ("Stripe live key", re.compile(r"(?<![A-Za-z0-9])[sr]k_live_[0-9a-zA-Z]{24,}")),
    # any casing (the Azure SDKs upper-case property names); a key of one repeated character (AAAA...=) is a fixture
    ("Azure connection-string key", re.compile(
        r"(?<![A-Za-z0-9])(?i:AccountKey|SharedAccessKey)=(?!([A-Za-z0-9+/])\1+={0,2}(?![A-Za-z0-9+/=]))[A-Za-z0-9+/]{30,}={0,2}")),
    ("Authorization header credential", AUTH_HEADER),
    ("Hardcoded credential", AssignedCredential()),
    ("Env-style credential", ENV_ASSIGNMENT),
    ("Credential in a URL", UrlCredential()),  # after the name-based rules, so a named setting keeps its finding name
    ("Credential in a URL", UrlQueryCredential()),
]
# PEM bodies are 64-character base64 lines; a hunk that edits the middle of a key file has no BEGIN line.
KEY_FILE_RE = re.compile(r"(?:\.pem|\.key|\.p12|\.pfx|\.ppk|\.asc|\.pgp)$|(?:^|/)id_(?:rsa|dsa|ecdsa|ed25519)$", re.I)
BASE64_LINE_RE = re.compile(r"[A-Za-z0-9+/]{60,}={0,2}")
# Known limit: without its armor line, wrapped base64 data (a binary, image or font fixture at 64 columns) looks the
# same as a key body and is refused too; `exclude_paths` leaves such a fixture file out.
# A full PEM/armor body line is exactly 64 base64 characters. In any file, one that mixes upper case, lower case and
# digits is key material even when its BEGIN line is outside the hunk (a YAML block scalar or a triple-quoted string
# more than three lines in); a line inside a visible CERTIFICATE / PUBLIC KEY block is public, not a secret.
PEM_BODY_RE = re.compile(  # 64 columns (PEM) or 70 (OpenSSH private keys)
    r"(?=[A-Za-z0-9+/]*[A-Z])(?=[A-Za-z0-9+/]*[a-z])(?=[A-Za-z0-9+/]*[0-9])(?:[A-Za-z0-9+/]{64}|[A-Za-z0-9+/]{70})")
PUBLIC_BLOCK_RE = re.compile(r"-----BEGIN (?:[A-Z]+ )*(?:CERTIFICATE|PUBLIC KEY)(?: BLOCK)?-----")
PEM_BODY_NAME = "Key material line (its BEGIN line is outside the diff)"
PUBLIC_END_RE = re.compile(r"-----END (?:[A-Z]+ )*(?:CERTIFICATE|PUBLIC KEY)(?: BLOCK)?-----")
PEM_TAIL_RE = re.compile(r"[A-Za-z0-9+/]{1,69}={0,2}")  # the shorter last line of a PEM / OpenSSH body


def pem_tail_line(text: str) -> bool:
    core = text.strip().rstrip(",").strip("'\"")
    core = core[:-2] if core.endswith("\\n") else core
    return bool(PEM_TAIL_RE.fullmatch(core.strip("'\"")))


def pem_body_line(text: str) -> bool:
    """A line that is, after indentation, quotes, a trailing comma and a `\\n` escape, one full PEM body line."""
    core = text.strip().rstrip(",").strip("'\"")
    core = core[:-2] if core.endswith("\\n") else core
    return bool(PEM_BODY_RE.fullmatch(core.strip("'\"")))
Finding = tuple[str, "int | None", str]


SLASH_COMMENT_RE = re.compile(
    r"(?:\.(?:jsx?|mjs|cjs|tsx?|java|kts?|go|rs|cs|swift|c|h|cc|cpp|hpp|scala|dart|vue|svelte|astro|groovy|gvy|gradle|proto"
    r"|sol|zig|jsonc|json5|mm|hx)|(?:^|/)Jenkinsfile[^/]*)$", re.I)  # `//` comments, no `#`


def comment_markers(path: str) -> str:
    """The comment markers of the file's language: "//" for C-like languages, "#//" for PHP and Terraform, "#" for everything else
    (Python's `//` is floor division, a shell `#` is a comment, a C-like `#` is not)."""
    if SLASH_COMMENT_RE.search(path):
        return "//"
    return "#//" if path.lower().endswith((".php", ".tf", ".tfvars", ".hcl")) else "#"


def comment_only(line: str, markers: str = "#") -> bool:
    """A blank line, or one that holds only a comment in the file's language."""
    stripped = line.strip()
    return (not stripped or ("#" in markers and stripped.startswith("#"))
            or ("//" in markers and stripped.startswith("//")))


def strip_source_comment(line: str, markers: str = "#") -> str:
    """The line without a trailing comment: the delimiter is the first marker outside a string literal that starts the
    line, follows whitespace, or follows an opening bracket or comma (`f(# note`), so the comment text may contain quotes."""
    hash_ok, slash_ok = "#" in markers, "//" in markers
    quote, i = None, 0
    while i < len(line):
        ch = line[i]
        if quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "\"'`":
            quote = ch
        elif ((hash_ok and ch == "#") or (slash_ok and line.startswith("//", i))) and (
                i == 0 or line[i - 1].isspace() or line[i - 1] in "([{,;"):
            return line[:i].rstrip()
        i += 1
    return line


class MultiLine:
    """Constructs that span lines. `feed` takes one content line at a time (state resets at each hunk) and returns extra
    strings to scan with the line:

    - a YAML block scalar, `NAME_KEY: |` (or `>`, `|-`, `|2-`...): every following blank line or line indented past the
      key is the value
    - a triple-quoted string opened at the end of an assignment line: every following line up to the closing delimiter
    - an assignment whose line ends with an open parenthesis (`NAME = (`, `NAME = os.getenv(`): the lines up to the
      closing parenthesis, joined (so adjacent literals are one value and a fallback argument stays with its name)
    - a trailing backslash (Dockerfile `ENV NAME_KEY` then the value on the next line, shell `export NAME_KEY=`): the
      continued lines joined into one logical line"""
    BLOCK_HEADER = re.compile(r"(?<![A-Za-z0-9_.\-$])[A-Za-z][A-Za-z0-9_.\-]*['\"]?\s*:\s*" + BLOCK_INDICATOR + r"\s*(?:#.*)?$")
    MAX_PAREN = 1000
    TRIPLE_OPEN = re.compile(r"[:=]\s*(?:[rRbBuUfF]{1,2})?(\"\"\"|''')\s*$")
    MAX_LINES = 200  # a construct that never closes stops being followed after this many lines
    MAX_CARRY = 300  # only the tail of a continued line is carried: a name and its value are on adjacent lines

    def __init__(self, comments: str = "#"):
        self.comments = comments  # the comment markers of the file's language: "#", "//" or "#//"
        self.block = None  # (indent, header line) inside a block scalar
        self.triple = None  # (delimiter, header line) inside a triple-quoted string
        self.paren = None  # (header line, open depth, fragments so far) inside a parenthesised expression
        self.carry = ""  # the logical line so far while a trailing backslash continues it
        self.lines = 0

    @staticmethod
    def opens_assigned_call(line: str) -> bool:
        """The line ends with an open parenthesis and contains an assignment (`=` that is not part of `==`, `!=`, `<=`,
        `>=`, `:=`, or a YAML / annotation colon), not a comparison."""
        return line.rstrip().endswith("(") and bool(re.search(r"(?<![=!<>:])=(?!=)|:(?=\s)", line))

    def feed(self, line: str) -> list[str]:
        extra = []
        logical = line
        if self.carry:
            logical = self.carry + " " + line.lstrip()
            extra.append(logical)
        body = logical.rstrip()
        self.carry = body[:-1].rstrip()[-self.MAX_CARRY:] if body.endswith("\\") else ""
        stripped = line.strip()
        indent = len(line) - len(line.lstrip())
        if self.block is not None:
            block_indent, header = self.block
            if not stripped or indent > block_indent:
                self.lines += 1
                if stripped:
                    extra.append(header + "\n" + line)
                if self.lines > self.MAX_LINES:
                    self.block = None
                return extra  # scalar text is never itself a header
            self.block = None
        if self.triple is not None:
            delimiter, header = self.triple
            self.lines += 1
            if stripped:
                extra.append(header + stripped + delimiter)
            if delimiter in re.sub(r"\\.", "", line) or self.lines > self.MAX_LINES:  # an escaped delimiter is content
                self.triple = None
            return extra
        if self.paren is not None:
            header, depth, buffer = self.paren
            self.lines += 1
            fragment = strip_source_comment(stripped, self.comments)
            plain = re.sub(r"\"[^\"]*\"|'[^']*'", "", fragment)
            depth += plain.count("(") - plain.count(")")
            buffer = (buffer + " " + fragment).strip()
            if '"' in fragment or "'" in fragment:  # only a line that adds a literal can complete a credential
                extra.append(header + " " + buffer)
            keep = depth > 0 and self.lines <= self.MAX_LINES and len(buffer) <= self.MAX_PAREN
            self.paren = (header, depth, buffer) if keep else None
            return extra
        header = self.BLOCK_HEADER.search(line)
        if header:  # the key's own column: after the dash of a YAML sequence entry
            self.block, self.lines = (header.start(), stripped), 0
        elif self.opens_assigned_call(strip_source_comment(line, self.comments)):  # `NAME = (` or `NAME = os.getenv(  # note`
            opener = strip_source_comment(line, self.comments).rstrip()
            plain = re.sub(r"\"[^\"]*\"|'[^']*'", "", opener)
            depth = plain.count("(") - plain.count(")")
            if depth > 0:
                self.paren, self.lines = (opener, depth, ""), 0
        else:
            opened = self.TRIPLE_OPEN.search(line)
            if opened:
                self.triple, self.lines = (opened.group(1), line.rstrip()), 0
        return extra


UNMATCHABLE_DELIMITER = "\n"  # no diff line equals it: the literal body runs to the end of the hunk


def heredoc_delimiter(word: str) -> str:
    """Bash quote removal on a heredoc word: `'EOF'`, `"EOF"`, `\\EOF`, `E"OF"` and ANSI-C `$'EOF'` all end at EOF, and
    a `$` inside quotes is kept (`'EOF$'` ends at `EOF$`). An ANSI-C word with escapes (`$'EOF\\\\'`, `$'E\\xc3\\xa9'`)
    is not decoded: its delimiter is one no line can equal, so the body stays literal to the end of the hunk. That is
    a false positive at worst on unusual shell, never a password let through by a mis-decoded delimiter."""
    out, quote, i = [], "", 0
    while i < len(word):
        ch = word[i]
        if quote == "ansi":
            if ch == "'":
                quote = ""
            elif ch == "\\":
                return UNMATCHABLE_DELIMITER
            else:
                out.append(ch)
        elif quote:
            if ch == quote:
                quote = ""
            elif quote == '"' and ch == "\\" and i + 1 < len(word) and word[i + 1] in '"\\$`':
                i += 1
                out.append(word[i])
            else:
                out.append(ch)
        elif word.startswith("$'", i):  # ANSI-C quoting opens here: the `$` is syntax
            quote = "ansi"
            i += 1
        elif ch in "'\"":
            quote = ch
        elif ch == "\\" and i + 1 < len(word):
            i += 1
            out.append(word[i])
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def live_shell_positions(text: str, stops, shell: bool = True) -> dict:
    """For each index in `stops`, whether shell text up to it leaves a `<<` there live: no comment has started (`#` at
    the start or after whitespace) and no quote is open in the innermost command, so `# use cat <<'EOF'` or
    `echo "cat <<'EOF'"` opens no heredoc while `config="$(cat <<'EOF'` does. A backtick is a command substitution in a
    shell file and a code span (text) in Markdown. One pass over the line, however many stops."""
    wanted, live = sorted(set(stops)), {}
    frames = [["cmd", ""]]  # each nested command (`$(` or a shell backtick) with its own open quote
    i = k = 0
    while k < len(wanted):
        while k < len(wanted) and wanted[k] <= i:
            live[wanted[k]] = frames[-1][1] == ""
            k += 1
        if i >= len(text) or k >= len(wanted):
            break
        ch = text[i]
        kind, q = frames[-1]
        if q == "'" or q == "span":
            if ch == ("'" if q == "'" else "`"):
                frames[-1][1] = ""
        elif ch == "\\":  # outside single quotes a backslash escapes the next character: `\\$(` is text
            i += 1
        elif q == '"':
            if ch == '"':
                frames[-1][1] = ""
            elif text.startswith("$(", i):
                frames.append(["sub", ""])
                i += 1
            elif ch == "`" and shell:  # a backtick substitution runs inside double quotes too
                if kind == "tick":
                    frames.pop()
                else:
                    frames.append(["tick", ""])
        elif text.startswith("$(", i):
            frames.append(["sub", ""])
            i += 1
        elif ch == ")" and kind == "sub":
            frames.pop()
        elif ch == "`":
            if not shell:
                frames[-1][1] = "span"
            elif kind == "tick":
                frames.pop()
            else:
                frames.append(["tick", ""])
        elif ch in "'\"":
            frames[-1][1] = ch
        elif ch == "#" and (i == 0 or text[i - 1].isspace()):
            live.update((w, False) for w in wanted[k:])  # a comment: nothing after it runs
            break
        i += 1
    return live


def live_shell_prefix(prefix: str, shell: bool = True) -> bool:
    """Whether shell text up to its end leaves a `<<` there live (see live_shell_positions)."""
    return live_shell_positions(prefix, [len(prefix)], shell)[len(prefix)]


def secret_name(text: str, code: bool = False, path: str = "", literal: bool = False) -> str | None:
    """Name of the first credential pattern found in `text`, or None. `code=True`: a source-file line. `path`, when
    given, lets language-specific rules apply (PowerShell member lookups)."""
    token = IN_POWERSHELL.set(bool(POWERSHELL_FILE_RE.search(path)))
    body = LITERAL_BODY.set(literal)
    try:
        for name, pattern in SECRET_PATTERNS:
            if (pattern.search(text, code) if pattern is ENV_ASSIGNMENT else pattern.search(text)):
                return name
        return None
    finally:
        LITERAL_BODY.reset(body)
        IN_POWERSHELL.reset(token)


def file_secret(path: str, text: str, code: bool | None = None, lang: str | None = None,
                literal: bool = False) -> str | None:
    """Credential name for a line of `path`. Content lines are judged by the file type; diff header and hunk header
    lines pass code=False (a path in a header is literal text, not an expression)."""
    name = secret_name(text, code=bool(CODE_FILE_RE.search(path)) if code is None else code,
                       path=(path if lang is None else lang) if code is None else "", literal=literal)
    if not name and KEY_FILE_RE.search(path) and BASE64_LINE_RE.fullmatch(text.strip()):
        name = "Key material in a key file"
    if not name and code is None and pem_body_line(text):
        name = PEM_BODY_NAME
    return name


PATH_LABEL = "a file path or header line in the diff"


def scan_for_secrets(raw_diff: str, texts=(), ignored: "set[str] | frozenset[str]" = frozenset()) -> list[Finding]:
    """[(where, line, pattern name)] for every sent line that looks like a credential.

    `texts` are extra (label, text) strings that also go into the request (PR title, description, each branch
    name, omitted file names, the /review note). Values are never returned, and a path that itself holds a
    credential is reported with a generic label, so a finding can be posted publicly without repeating a secret.
    Each content line is also checked joined to the line before it, so `"api_key":` followed by `"value"` on
    the next line is caught.
    """
    findings: list[Finding] = []
    for label, text in texts:
        prev_line, ctx = None, MultiLine()
        for text_line in diff_lines(text or ""):
            extras = ctx.feed(text_line)
            name = secret_name(text_line)
            if not name and prev_line is not None:  # a name on one line, its value on the next
                name = secret_name(prev_line + "\n" + text_line)
            name = name or next(filter(None, map(secret_name, extras)), None)  # block scalar, triple quotes, continuation
            if name:
                findings.append((label, None, name))
                break
            prev_line = text_line
    for path, section in split_diff(raw_diff):
        if is_private(section, ignored) or is_excluded(path):
            continue  # not sent (an excluded file's name is scanned via `texts`, since the prompt lists omitted files)
        # A rename or copy across file types: each side's lines are judged by that side's own path (a removed
        # `.env` line stays an env line after a rename to `config.py`), and a context line by both.
        old_path, new_path = section_paths(section) or (path, path)
        old_path, new_path = old_path or new_path or path, new_path or old_path or path
        side_path = {"old": old_path, "new": new_path}
        is_code = {side: bool(CODE_FILE_RE.search(side_path[side])) for side in ("old", "new")}
        path_name = secret_name(old_path) or secret_name(new_path)
        where = PATH_LABEL if path_name else path
        if path_name and (PATH_LABEL, None, path_name) not in findings:
            findings.append((PATH_LABEL, None, path_name))  # the path is in every header line that is sent
        new_ln = None

        def fresh_sides():
            return ({side: MultiLine(comment_markers(side_path[side])) for side in ("old", "new")},
                    {"old": (None, None), "new": (None, None)})

        sides, prev = fresh_sides()
        literal_run: dict[str, list[str]] = {"old": [], "new": []}  # a header spread over several literal lines
        # Per diff side (a context line counts for both): inside a visible BEGIN CERTIFICATE / PUBLIC KEY block, and
        # the run of consecutive full PEM body lines, held until it ends. Two or more are key material, one alone is
        # more likely a hash, and a run that ends at a visible END CERTIFICATE / END PUBLIC KEY line is public.
        public_block = {"old": False, "new": False}
        # inside a PowerShell here-string (@'...'@ or @"..."@) the lines are text, not statements: no lookup exemptions
        # and inside a quoted shell heredoc (<<'EOF' ... EOF) or @'...'@ nothing expands: references are literal text
        ps_here: dict = {"old": None, "new": None}

        def lang_path(side: str) -> str:
            return "" if ps_here[side] else side_path[side]

        def literal_body(side: str) -> bool:  # ("ps", literal, "") or ("sh", [[literal, delimiter, dash], ...])
            state = ps_here[side]
            if not state:
                return False
            return bool(state[1]) if state[0] == "ps" else any(literal for literal, _, _ in state[1])

        pem_run: dict[str, list[Finding]] = {"old": [], "new": []}
        emitted: set[int] = set()  # a context line sits in both sides' runs: report it once

        def end_pem_run(side: str, ending: str | None) -> None:
            run = pem_run[side]
            if len(run) >= 2 and not (ending and PUBLIC_END_RE.search(ending)):
                for finding in run:
                    if id(finding) not in emitted:
                        emitted.add(id(finding))
                        findings.append(finding)
            run.clear()

        for line in diff_lines(section):
            m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
            if m:
                new_ln = int(m.group(1))
                sides, prev = fresh_sides()
                for side in ("old", "new"):
                    literal_run[side] = []  # fragments from different places in the file never join
                    public_block[side] = False
                    ps_here[side] = None  # the unseen lines between hunks may have closed it
                    end_pem_run(side, None)
                name = file_secret(path, line, code=False)  # the hunk header's trailing function context is sent too
                if name:
                    findings.append((where, None, name))
                continue
            if new_ln is None:  # file header lines before the first hunk
                name = file_secret(path, line, code=False)
                header = (PATH_LABEL, None, name)
                if name and header not in findings:  # the path may hold the secret: do not echo it; report once
                    findings.append(header)
                continue
            if line.startswith("\\"):
                continue
            # an unprefixed fragment (should not occur once \r is preserved) keeps its first character
            content = line[1:] if line[:1] in (" ", "+", "-") else line
            # a context line belongs to both sides of the hunk, a removed line to the old side, an added line to the new one
            touched = ("old",) if line.startswith("-") else ("new",) if line.startswith("+") else ("old", "new")
            extras = [(side, extra) for side in touched for extra in sides[side].feed(content)]
            for side in touched:
                if PUBLIC_BLOCK_RE.search(content):
                    public_block[side] = True
                elif "-----END " in content:
                    public_block[side] = False
            name = next(filter(None, (file_secret(side_path[side], content, lang=lang_path(side), literal=literal_body(side))
                                      for side in touched)), None)
            if name == PEM_BODY_NAME and all(public_block[side] for side in touched):
                name = None
            for side in touched:  # a name on one line, its quoted value on the next (on the same side of the diff)
                prev_content, prev_name = prev[side]
                if not name and prev_content is not None and not prev_name:
                    name = secret_name(prev_content + "\n" + content, code=is_code[side], path=lang_path(side),
                                       literal=literal_body(side))
            if not name:  # a block scalar, a triple-quoted string or a backslash-continued line spanning several lines
                name = next(filter(None, (secret_name(extra, code=is_code[side], path=lang_path(side), literal=literal_body(side))
                                          for side, extra in dict.fromkeys(extras))), None)
            for side in touched:  # "Bearer " / "A1b2" / "C3d4" on three or more lines: one header
                run = literal_run[side]
                if run and comment_only(content, comment_markers(side_path[side])):
                    continue  # a comment or blank line inside a literal sequence keeps the run open, unjoined
                if run and LITERAL_CONTINUATION_RE.match(content):
                    run.append(content)
                    del run[:-12]
                else:
                    run[:] = [content]
                joined_run = "\n".join(strip_source_comment(x, comment_markers(side_path[side])) for x in run)
                if not name and len(run) >= 2 and AUTH_HEADER.search(joined_run):  # trailing comments cut first
                    name = "Authorization header credential"
            for side in touched:
                prev[side] = (content, name)
            for side in touched:
                state = ps_here[side]
                if state and state[0] == "ps":
                    if PS_HERE_END_RE.match(content):
                        ps_here[side] = None
                elif state:  # a line that IS a pending delimiter closes that heredoc (`<<-` allows leading tabs only)
                    # in any order: nesting (`<<PY "$(cat <<'ENV'`) and arithmetic (`$((1 << 2))`) make text order
                    # unreliable, so the body stays literal while any quoted heredoc is pending
                    state[1][:] = [e for e in state[1] if (content.lstrip("\t") if e[2] else content) != e[1]]
                    if not any(literal for literal, _, _ in state[1]):
                        ps_here[side] = None
                elif POWERSHELL_FILE_RE.search(side_path[side]) and PS_HERE_START_RE.search(content):
                    ps_here[side] = ("ps", content.rstrip().endswith("@'"), "")
                elif not is_code[side]:  # shell, Markdown, config: `cout << 'x'` in source is no heredoc
                    # every heredoc on the command, in order: bodies follow one after another; only quoted ones are literal
                    shell = not side_path[side].endswith(".md")
                    openers = list(HEREDOC_WORD_RE.finditer(content))
                    live = live_shell_positions(content, [o.start() for o in openers], shell) if openers else {}
                    queue = [[any(q in o.group(2) for q in "'\"\\"), heredoc_delimiter(o.group(2)), bool(o.group(1))]
                             for o in openers if live[o.start()]]
                    if len(queue) > 64:  # no real command has this many: stay literal to the hunk's end, in bounded time
                        queue = [[True, UNMATCHABLE_DELIMITER, False]]
                    if any(literal for literal, _, _ in queue):
                        ps_here[side] = ("sh", queue)
            removed = line.startswith("-")
            finding = (f"{where} (removed line)", None, name) if removed else (where, new_ln, name)
            if name == PEM_BODY_NAME:
                for side in touched:
                    if not public_block[side]:
                        pem_run[side].append(finding)
            else:
                for side in touched:
                    if not (pem_run[side] and not name and pem_tail_line(content)):  # a short last body line keeps it open
                        end_pem_run(side, content)
                if name:  # added, removed or context line: every one is sent to the API
                    findings.append(finding)
            if not removed:
                new_ln += 1
        for side in ("old", "new"):
            end_pem_run(side, None)
    return findings


def secret_notice(findings: list[Finding]) -> str:
    def safe(where: str) -> str:  # the path is attacker-controlled: keep it inside its code span
        return re.sub(r"[`\r\n]", "'", where)

    shown = findings[:20]
    lines = [f"- `{safe(where)}{':' + str(line) if line is not None else ''}`: {name}" for where, line, name in shown]
    if len(findings) > len(shown):
        lines.append(f"- ...and {len(findings) - len(shown)} more")
    return (
        "**Review not sent: this PR looks like it contains credentials.** Nothing was sent to the Anthropic API. "
        "Added, removed and unchanged context lines are all sent in a review, so all of them are scanned.\n\n"
        + "\n".join(lines)
        + "\n\nThese values are already in this PR on GitHub, so rotate them even if you remove them from the diff. "
        "If they are false positives (fixtures, placeholders), re-run with `/review scan=off` to send it anyway, or "
        "add the file to `exclude_paths` in `.github/review/config.json` to leave just that file out of every review."
    )


# ---------------------------------------------------------------------- main


DIFF_TOO_LARGE_RE = re.compile(r"\bHTTP 406\b|exceeded the maximum number of (?:lines|files)|too_large", re.I)


def quote_git(path: str) -> str:
    """Git's C-style quoting (the inverse of unquote_git), applied to every path so a rebuilt header always parses."""
    out = []
    for byte in path.encode("utf-8"):
        ch = chr(byte)
        if ch in '"\\':
            out.append("\\" + ch)
        elif 32 <= byte < 127:
            out.append(ch)
        else:
            out.append(f"\\{byte:03o}")
    return '"' + "".join(out) + '"'


def files_api_diff(repo: str, pr: str) -> tuple[str, int]:
    """A unified diff rebuilt from the paginated per-file patches (`pulls/N/files`), for a PR whose full diff GitHub
    refuses (over 20,000 lines). Returns (diff, files GitHub sent no patch for: binary or too large)."""
    pages = json.loads(gh("api", "--paginate", "--slurp", f"repos/{repo or '{owner}/{repo}'}/pulls/{pr}/files") or "[]")
    parts, missing = [], 0
    for f in (f for page in pages for f in page):
        new, status = f["filename"], f.get("status", "modified")
        old = f.get("previous_filename") or new
        part = f"diff --git {quote_git('a/' + old)} {quote_git('b/' + new)}\n"
        if status in ("renamed", "copied") and old != new:
            verb = "rename" if status == "renamed" else "copy"
            part += f"{verb} from {quote_git(old)}\n{verb} to {quote_git(new)}\n"
        patch = f.get("patch")
        if patch is None:
            missing += 0 if status in ("renamed", "copied") and not f.get("changes") else 1  # a pure rename has none
        else:
            part += f"--- {'/dev/null' if status == 'added' else quote_git('a/' + old)}\n"
            part += f"+++ {'/dev/null' if status == 'removed' else quote_git('b/' + new)}\n"
            part += patch if patch.endswith("\n") else patch + "\n"
        parts.append(part)
    return "".join(parts), missing


def fetch_diff(repo: str, pr: str, repo_flag: list) -> tuple[str, str]:
    """(raw diff, warning). Falls back to the per-file patches when GitHub won't serve the whole diff."""
    try:
        return gh("pr", "diff", pr, *repo_flag), ""
    except RuntimeError as e:
        if not DIFF_TOO_LARGE_RE.search(str(e)):
            raise
    raw, missing = files_api_diff(repo, pr)
    warning = "GitHub would not return this PR's full diff (over its size limit), so it was rebuilt from per-file patches."
    if missing:
        warning += f" {missing} file(s) had no patch from GitHub (binary or too large) and were NOT reviewed."
    return raw, warning


def commenter_can_write(repo: str, author: str) -> bool | None:
    """True when the commenter has real write access (admin, maintain or write) to the repository, False when GitHub
    says they don't, None when GitHub couldn't be asked (the caller fails closed but says so). The workflow's
    author_association check also admits read-only collaborators and organization members, and each review spends
    API credits."""
    try:
        perm = json.loads(gh("api", f"repos/{repo}/collaborators/{author}/permission"))
    except Exception as e:  # noqa: BLE001 - fail closed
        print(f"::warning::Could not check {author}'s repository permission: {e}", file=sys.stderr)
        return None
    # `permission` is the base level (admin / write / read / none) even for a custom role, whose `role_name` is
    # its own name; maintain counts as write there
    return perm.get("permission") in ("admin", "write") or perm.get("role_name") in WRITE_ROLES


def run_review(args: argparse.Namespace) -> int:
    repo = args.repo or os.environ.get("REPO", "")
    pr = str(args.pr or os.environ.get("PR_NUMBER", ""))
    comment_id = os.environ.get("COMMENT_ID")
    body = args.comment if args.comment is not None else os.environ.get("COMMENT_BODY", "")
    post = not args.no_post
    started, deadline = time.monotonic(), CONFIG["limits"]["deadline_seconds"]
    if not pr:
        print("PR number required", file=sys.stderr)
        return 2
    if not repo:  # a local run without --repo: the checkout's repository, so posting never targets repos//...
        try:
            repo = json.loads(gh("repo", "view", "--json", "nameWithOwner"))["nameWithOwner"]
        except Exception as e:  # noqa: BLE001
            print(f"Could not tell which repository this is; pass --repo OWNER/NAME ({e})", file=sys.stderr)
            return 2
    repo_flag = ["--repo", repo]

    # Only someone with real write access may spend the key (in Actions; a local run uses your own gh login).
    # The workflow always posts; a `--no-post` step added to it would skip this gate.
    # The repository owner always has admin, so an owner's comment skips the API check: a token that can't read
    # permissions must not lock the owner out.
    author = os.environ.get("COMMENT_AUTHOR", "")
    owner = os.environ.get("COMMENT_ASSOCIATION", "") == "OWNER"
    if post and os.environ.get("GITHUB_ACTIONS") == "true" and not owner:
        allowed = commenter_can_write(repo, author) if author else False
        if allowed is None:  # a broken lookup must not look like "no access": say so on the PR
            post_review_comment(repo, pr, USAGE_MARKER, "Couldn't check the commenter's repository permission (the "
                                "GitHub API call failed; see the workflow log), so nothing was sent. Re-run `/review`.",
                                collapse_previous=False)
        if not allowed:
            print(f"`{author or 'unknown'}` lacks write access to {repo} (or it couldn't be checked); not reviewing.",
                  file=sys.stderr)
            react(repo, comment_id, "confused")
            return 1

    try:
        opts, note = parse_comment(body)
    except UsageError as e:
        text = f"Couldn't run the review: {e}\n\n{usage_text()}"
        print(text)
        if post:
            post_review_comment(repo, pr, USAGE_MARKER, text)  # collapses only older usage notices
            react(repo, comment_id, "confused")
        return 1

    # The 👀 acknowledgement is added by the workflow's first step, not here.

    usages: list = []  # completed attempts; read by the timeout handler
    model_called = False
    marker = f"<!-- claude-review:{opts['model_key']}:{opts['focus']} -->"
    reviewed_head = ""

    def current_head() -> str:
        return json.loads(gh("pr", "view", pr, *repo_flag, "--json", "headRefOid")).get("headRefOid") or ""

    try:
        # The deadline covers the GitHub calls too, so a stalled one still ends in a posted failure notice.
        arm_deadline(max(1, int(deadline - (time.monotonic() - started))))
        # gh pr diff takes no commit, so the head is read before and after it: a push in between means the diff
        # may mix two revisions. Read again once; a PR still moving is not reviewed.
        for _ in range(2):
            meta = json.loads(gh("pr", "view", pr, *repo_flag, "--json",
                                 "title,body,baseRefName,headRefName,headRefOid,additions,deletions,changedFiles"))
            raw_diff, diff_warning = fetch_diff(repo, pr, repo_flag)
            reviewed_head = meta.get("headRefOid") or ""
            if not reviewed_head or current_head() == reviewed_head:
                break
        else:
            msg = "The PR's head commit changed while its diff was being read. Nothing was sent; re-run `/review`."
            print(msg)
            if post:
                post_review_comment(repo, pr, marker, msg, collapse_previous=False)
                react(repo, comment_id, "confused")
            return 1
        ignored = ignored_paths(raw_diff, repo, meta["baseRefName"]) if repo else ignored_paths(raw_diff)
        diff, skipped = build_diff(raw_diff, ignored)
        # GitHub caps PR diffs (300 files); a short diff must not pass as a complete one.
        files_seen = len(split_diff(raw_diff))
        incomplete = diff_warning
        if files_seen < meta["changedFiles"]:
            incomplete = (f"{incomplete} " if incomplete else "") + (
                f"Only {files_seen} of {meta['changedFiles']} changed files were available from GitHub "
                "(PR diff limit). Files beyond the limit were NOT reviewed.")
        withheld = skipped.count(PRIVATE_LABEL)
        if withheld:  # tell the maintainer, not just the model, that part of the PR went unreviewed
            incomplete = (f"{incomplete} " if incomplete else "") + (
                f"{withheld} file(s) were withheld as private (`private_paths`, a force-added gitignored file, or an "
                "unreadable path) and were NOT reviewed.")
        if len(diff) > CONFIG["limits"]["max_diff_chars"]:
            msg = (f"This diff is {len(diff):,} characters after exclusions, over the "
                   f"{CONFIG['limits']['max_diff_chars']:,} limit. Nothing was sent to the API. "
                   "Split the PR, or raise `limits.max_diff_chars` in `.github/review/config.json`.")
            print(msg)
            if post:
                post_review_comment(repo, pr, marker, msg, collapse_previous=False)
                react(repo, comment_id, "confused")
            return 1

        if opts["scan"]:
            findings = scan_for_secrets(raw_diff, [
                ("PR title", meta["title"]), ("PR description", meta["body"] or ""),
                ("branch name", meta["headRefName"]), ("branch name", meta["baseRefName"]),
                ("review comment note", note),
                *[(PATH_LABEL, omitted) for omitted in skipped]], ignored)
            if findings:
                notice = secret_notice(findings)
                print(notice)
                if post:
                    # own marker: each new notice collapses the previous *notice*, never a review, so a remediation
                    # PR that keeps tripping the scan does not stack up notices
                    post_review_comment(repo, pr, SCAN_MARKER, notice)
                    react(repo, comment_id, "confused")
                return 1

        system = (HERE / "prompts" / f"{opts['focus']}.md").read_text(encoding="utf-8")
        system += "\n\n" + (HERE / "context.md").read_text(encoding="utf-8")
        user = (
            f"PR title: {meta['title']}\n"
            f"Branches: {meta['headRefName']} -> {meta['baseRefName']}\n"
            f"Size: +{meta['additions']} -{meta['deletions']} across {meta['changedFiles']} files\n"
            f"Files omitted from the diff (lockfiles/binaries/generated): {', '.join(skipped) or 'none'}\n\n"
            f"PR description:\n<pr_description>\n{meta['body'] or '(none)'}\n</pr_description>\n\n"
            f"<diff>\n{diff}</diff>\n"
        )
        if incomplete:
            user += f"\nNote: {incomplete} Say so in your Verdict.\n"
        if note:
            user += f"\nAdditional instructions from the repository owner:\n{note}\n"

        if args.dry_run:
            print(f"model={opts['model_id']} effort={opts['effort']} focus={opts['focus']} "
                  f"max_tokens={opts['max_tokens']}\nsystem chars={len(system)} user chars={len(user)}")
            print(user[:3000])
            return 0

        client = anthropic.Anthropic()
        effort = opts["effort"]
        model_called = True
        msg, request_id = call_model(client, opts, effort, system, user)
        usages.append(msg.usage)
        text = "".join(b.text for b in msg.content if b.type == "text").strip()

        # Safety net: thinking ate the whole budget and nothing was written. Retry once one
        # effort level lower so a review always lands; both attempts' cost is reported.
        retried_from = None
        lower = lower_effort(effort, opts["model_id"])
        time_left = deadline - (time.monotonic() - started)
        # An explicit max_tokens= is the caller capping spend, so it is never doubled by a retry.
        if (msg.stop_reason == "max_tokens" and not text and lower and opts["explicit_max"] is None
                and time_left > CONFIG["limits"]["retry_min_remaining_seconds"]):
            msg, request_id = call_model(client, opts, lower, system, user)
            usages.append(msg.usage)
            text = "".join(b.text for b in msg.content if b.type == "text").strip()
            retried_from, effort = effort, lower
            opts = {**opts, "max_tokens": budgets(opts, lower)[0]}

        disarm_deadline()
        produced = bool(text)  # before any placeholder text replaces it
        if msg.stop_reason == "refusal":
            cat = getattr(getattr(msg, "stop_details", None), "category", None)
            text = f"The model declined to review this diff (category: {cat or 'unspecified'}). Try a different `model=`."
        elif msg.stop_reason == "max_tokens":
            advice = (f"Output hit `max_tokens={opts['max_tokens']}` (thinking counts toward it). "
                      "Re-run with a higher `max_tokens=` or a lower `effort=`.")
            if not produced:
                note = ("> **No review was written: thinking used the entire output budget.** "
                        f"{advice} The cost below was still incurred.")
            else:
                note = f"> **{advice}**"
            text = f"{text}\n\n{note}".strip()
        elif not text:
            text = "The model returned no text. Re-run, or try a different `model=`."

        usd = estimate_cost(opts["prices"], usages)
        cost = f" · ~${usd:.3f}" if usd is not None else ""
        tokens_in, tokens_out = sum(u.input_tokens for u in usages), sum(u.output_tokens for u in usages)
        scan_note = "" if opts["scan"] else "**scan off** (not checked for credentials) · "
        head_note = f"head `{reviewed_head[:7]}` · " if reviewed_head else ""
        footer = (f"{FOOTER_START}`{opts['model_id']}` · effort `{effort}` · focus `{opts['focus']}` · {scan_note}{head_note}"
                  f"{tokens_in:,} in / {tokens_out:,} out{cost} · "
                  f"stop `{msg.stop_reason}` · `{request_id}` · re-run with `/review` for a fresh review; this one is then collapsed</sub>")
        warning = f"> :warning: **{incomplete}**\n\n" if incomplete else ""
        retry_note = ""
        if retried_from:
            if msg.stop_reason == "end_turn" and produced:
                retry_note = (f"> :information_source: Effort `{retried_from}` used its entire output budget before "
                              f"writing anything; this review is from an automatic retry at `{effort}`.\n\n")
            else:
                if msg.stop_reason == "refusal":
                    outcome = "was declined by the model"
                else:
                    outcome = "was cut off partway" if produced else "did not produce a review either"
                retry_note = (f"> :information_source: Effort `{retried_from}` used its entire output budget, and the "
                              f"automatic retry at `{effort}` {outcome}.\n\n")
        stale = ""
        if reviewed_head:  # a push while the model ran: say which commit this review covers
            try:
                now = current_head()
            except Exception as e:  # noqa: BLE001 - the review is still worth posting
                print(f"::warning::Could not re-read the PR head before posting: {e}", file=sys.stderr)
                now = ""
            if now and now != reviewed_head:
                stale = (f"> :warning: **This review covers `{reviewed_head[:7]}`; the PR has moved on to `{now[:7]}` "
                         "since.** Re-run `/review` for the new head.\n\n")
        review = stale + warning + retry_note + text + footer
        print(review)
        if post:
            # only a finished review supersedes earlier ones: an empty, cut-off or declined run leaves them visible
            post_review_comment(repo, pr, marker, review, collapse_previous=produced and msg.stop_reason == "end_turn",
                                also_collapse=(SCAN_MARKER, USAGE_MARKER))
            react(repo, comment_id, "rocket")
        return 0

    except ReviewTimeout:
        spent = estimate_cost(opts["prices"], usages)
        err = (f"The review timed out after {CONFIG['limits']['deadline_seconds'] // 60} minutes."
               + (" Tokens the in-flight request had generated are still billed" if model_called else
                  " No request had reached the model yet")
               + (f", on top of ~${spent:.3f} for the attempt(s) that completed" if usages and spent is not None else "")
               + (f", on top of {len(usages)} completed attempt(s) ({sum(u.input_tokens for u in usages):,} in / "
                  f"{sum(u.output_tokens for u in usages):,} out tokens; no price table for `{opts['model_id']}`)"
                  if usages and spent is None else "")
               + (". Re-run with a lower `effort=` or a smaller `max_tokens=`." if model_called else
                  ": the GitHub or git calls before it stalled. Re-run `/review`."))
    except anthropic.RateLimitError:
        err = "Anthropic rate limit hit. Try again in a minute."
    except anthropic.AuthenticationError:
        err = "Anthropic authentication failed. Check the `ANTHROPIC_API_KEY` repo secret."
    except anthropic.BadRequestError as e:
        err = f"Anthropic rejected the request: {e.message[:400]}"
    except anthropic.APIStatusError as e:
        err = f"Anthropic API error ({e.status_code}). Try again."
    except anthropic.APIConnectionError:
        err = "Could not reach the Anthropic API."
    except Exception as e:  # noqa: BLE001 - surface anything else without leaking env
        err = f"Review failed: {type(e).__name__}: {str(e)[:300]}"
    finally:
        disarm_deadline()  # every early return inside the try ran with the deadline armed
    print(err, file=sys.stderr)
    if post:
        try:  # reporting the failure must never mask it
            post_review_comment(repo, pr, marker, f"Review failed: {err}", collapse_previous=False)
            react(repo, comment_id, "confused")
        except Exception as e:  # noqa: BLE001
            print(f"Could not post the failure comment: {e}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--pr")
    ap.add_argument("--repo")
    ap.add_argument("--comment", help="comment text (default: $COMMENT_BODY)")
    ap.add_argument("--no-post", action="store_true", help="print the review instead of commenting")
    ap.add_argument("--dry-run", action="store_true", help="build the request but do not call the API")
    sys.exit(run_review(ap.parse_args()))
