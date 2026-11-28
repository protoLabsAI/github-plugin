"""GitHub READ tools over `gh` — always registered (read-only is the safe default).

Fifteen tools, all implemented: six ported from protoAgent's tools/github_tools.py
(PRs, issues, diffs, CI), the repo-content readers (`github_read_file`,
`github_read_pr_file`, `github_repo_contents`, `github_path_exists`), `github_pr_diff`,
`github_status` (the self-diagnosis probe — is `gh` installed / authenticated), and the
PM verbs (v0.7.0): `github_list_prs` (the PR board: draft / review decision / merge
state), `github_issue_comments` (the thread on an issue or PR), and
`github_search_issues` (dedupe BEFORE filing). `github_get_pr` carries the merge
readiness picture — review decision, mergeability, a checks summary, the reviews.
Each tool takes an `owner/name` repo — or falls back to the configured default when
it's omitted (a LIVE getter, so a Settings edit or an onboarded project is seen by the
next call) — and degrades to a readable, classified `Error: ...` string (not
authenticated / repo not found / rate-limited / `gh` missing) instead of raising.
"""

from __future__ import annotations

import asyncio
import re

from langchain_core.tools import tool

from .gh_cli import bad_repo, check_gh_error, dicts, error_kind, parse_json, run_gh
from .gh_issue import current_default, default_repo_error, resolve_repo, scoped_default

# Error-relevant lines to surface from a failed CI log (github_run_failure).
_CI_ERR_RE = re.compile(
    r"(error|fail|✕|✗|×|not ok|exit code|command not found|exception|traceback|"
    r"assertion|timeout|expected .* to|cannot |refused|unauthorized|forbidden|panic|fatal)",
    re.IGNORECASE,
)


_MAX_PR_CHARS = 12000  # Default total output bound for PRs and issues
_MAX_BODY_CHARS = 60000
_MAX_REVIEWS = 10
_MAX_COMMENT_CHARS = 1000

# github_read_file / github_read_pr_file: the per-call bound on the FILE CONTENT (the
# marker line and read_pr_file's header ride on top). The docstrings state it as a plain
# literal (an f-string docstring ships no description) — a test pins that they agree.
_MAX_FILE_CHARS = 20000


def _bad_line_range(start_line: int, end_line: int) -> str | None:
    """The error for an unusable 1-based inclusive line range, or None. Checked BEFORE any
    `gh` call, so a bad range never spends a network round trip."""
    if start_line < 1:
        return f"Error: start_line must be >= 1 (lines are 1-based); got {start_line}."
    if end_line < 0:
        return f"Error: end_line must be >= start_line, or 0 for 'to the end of the file'; got {end_line}."
    if end_line and end_line < start_line:
        return (
            f"Error: end_line ({end_line}) is before start_line ({start_line}) — "
            "pass end_line >= start_line, or 0 to read to the end of the file."
        )
    return None


def _split_lines(text: str) -> list[str]:
    """Split on \\n ONLY, keeping each line's ending, so ``"".join(lines) == text``.
    (``str.splitlines`` also breaks on \\r, \\f, \\u2028 … and would disagree with every
    editor's and GitHub's line numbers.)"""
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _render_file(
    text: str, start_line: int = 1, end_line: int = 0, *, path: str = "", cap: int = _MAX_FILE_CHARS
) -> tuple[bool, str]:
    """Slice a file's raw content to a line range and bound it — ``(ok, output)``.

    A whole-file read that fits the cap comes back UNCHANGED (byte-identical, no
    marker). Anything else — a requested range, or a read over the cap — ends with ONE
    marker line (issue #31), always naming the file's total line count:

    - ``… [truncated: showed lines A-B of N (20000-char cap); continue with start_line=B+1]``
      — the cut is at a LINE boundary, never mid-line, so no reader mistakes it for
      broken code; the shown text (minus the newline before the marker) is within the
      cap, the same rule as the unchanged whole-file read. ``, end_line=E`` is added when
      the caller's own end_line is still ahead.
    - ``… [truncated mid-line: line A of N alone is L chars (20000-char cap), showed its
      first 20000; continue with start_line=A+1]`` — the one exception: a single line
      longer than the whole cap (minified code) can't be shown whole.
    - ``… [showed lines A-B of N; continue with start_line=B+1]`` or
      ``… [showed lines A-B of N; end of file]`` — a range returned in full.

    ``ok`` is False (with an ``Error: …`` message) for a bad range or a start_line past
    the end of the file.
    """
    if err := _bad_line_range(start_line, end_line):
        return False, err
    ranged = start_line != 1 or end_line != 0
    if not ranged and len(text) <= cap:
        return True, text
    lines = _split_lines(text)
    total = len(lines)
    if start_line > total:
        return (
            False,
            f"Error: start_line={start_line} is past the end of {path or 'the file'} — it has {total} line(s).",
        )
    last = min(end_line, total) if end_line else total  # the last line the caller asked for

    def tail(shown_to: int) -> str:
        if shown_to >= total:
            return "end of file"
        more = f"continue with start_line={shown_to + 1}"
        if shown_to < last < total:  # cut INSIDE a range that stops short of EOF: keep its end
            more += f", end_line={last}"
        return more

    shown: list[str] = []
    size = 0
    for line in lines[start_line - 1 : last]:
        # A line's own newline doesn't count against the cap: it is the separator before
        # the marker (or the end of the shown text), not content.
        if size + len(line.removesuffix("\n")) > cap:
            break
        shown.append(line)
        size += len(line)
    if not shown:  # the first requested line alone is over the cap — the only mid-line cut
        first = lines[start_line - 1].removesuffix("\n")
        body = first[:cap]
        marker = (
            f"… [truncated mid-line: line {start_line} of {total} alone is {len(first)} chars "
            f"({cap}-char cap), showed its first {cap}; {tail(start_line)}]"
        )
    else:
        body = "".join(shown)
        shown_to = start_line + len(shown) - 1
        if shown_to < last:
            marker = (
                f"… [truncated: showed lines {start_line}-{shown_to} of {total} ({cap}-char cap); {tail(shown_to)}]"
            )
        else:
            marker = f"… [showed lines {start_line}-{shown_to} of {total}; {tail(shown_to)}]"
    return True, body + ("" if body.endswith("\n") else "\n") + marker


_MAX_HINT_ENTRIES = 60  # directory entries listed in a missing-path hint
_MAX_HINT_PROBES = 4  # parent directories probed before giving up (a 404 costs a call each)


async def _missing_path_hint(repo: str, path: str, ref: str) -> str | None:
    """For a contents read that 404'd: the nearest EXISTING parent directory and its
    entries, or None when no probed parent exists (then the repo or ref is the problem).

    A bare 404 reads to a model as "repo not accessible", so it guesses sibling paths one
    call at a time (a review burned 20+ reads on invented filenames). Listing the
    directory that does exist turns that into one pick."""
    parts = [p for p in path.strip().strip("/").split("/") if p]
    parents = ["/".join(parts[:i]) for i in range(len(parts) - 1, -1, -1)][:_MAX_HINT_PROBES]
    for parent in parents:
        args = ["api", "--method", "GET", f"repos/{repo}/contents/{parent}" if parent else f"repos/{repo}/contents"]
        if ref.strip():
            args += ["-f", f"ref={ref.strip()}"]
        rc, out, serr = await run_gh(args)
        if rc != 0:
            if error_kind(rc, serr or out) != "not_found":
                return None  # auth / rate limit — not evidence about the path
            continue
        items, perr = parse_json(out, (list,))
        if perr:
            return None
        entries = sorted(
            f"{e.get('name', '?')}/" if e.get("type") == "dir" else str(e.get("name", "?")) for e in dicts(items)
        )
        shown = ", ".join(entries[:_MAX_HINT_ENTRIES])
        more = f", … (+{len(entries) - _MAX_HINT_ENTRIES} more)" if len(entries) > _MAX_HINT_ENTRIES else ""
        at = f" at {ref.strip()[:12]}" if ref.strip() else ""
        return (
            f"Error: '{path}' does not exist in {repo}{at} — the repo and ref are fine, the PATH is wrong. "
            f"The nearest existing directory '{parent or '.'}' contains: {shown}{more}. "
            "Pick from these (or list a subdirectory with github_repo_contents) instead of guessing another path."
        )
    return None


# statusCheckRollup carries two shapes (verified against gh 2.92): a CheckRun
# {name, status: COMPLETED|IN_PROGRESS|QUEUED|…, conclusion: SUCCESS|FAILURE|SKIPPED|
# CANCELLED|NEUTRAL|TIMED_OUT|ACTION_REQUIRED|""} and a StatusContext {context,
# state: SUCCESS|PENDING|FAILURE|ERROR|EXPECTED}.
_CHECK_FAIL = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"}
_CHECK_SKIP = {"SKIPPED", "NEUTRAL", "STALE"}


def _login(actor) -> str:
    """``author.login`` from a gh actor object — ``?`` for a missing/null/scalar actor."""
    return str(actor.get("login") or "?") if isinstance(actor, dict) else "?"


def _one_line(text: str, cap: int) -> str:
    """Collapse whitespace and cap — for a review/comment excerpt on one line."""
    t = " ".join((text or "").split())
    return t if len(t) <= cap else t[: cap - 1] + "…"


# A review bot (CodeRabbit) opens a thread's first comment with HTML-comment markers and
# collapsible <details>…</details> analysis chains that routinely overrun the per-body cap
# and bury the actual finding (which the bot writes AFTER them). Strip both before capping.
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_DETAILS_RE = re.compile(r"<details\b[^>]*>.*?</details>", re.DOTALL | re.IGNORECASE)
_SUMMARY_RE = re.compile(r"<summary\b[^>]*>(.*?)</summary>", re.DOTALL | re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _strip_review_boilerplate(raw: str) -> str:
    """Drop HTML comments and <details>…</details> blocks from a review comment body, then
    collapse whitespace, so the finding survives the cap instead of the boilerplate. If
    stripping leaves nothing, fall back to the first <summary> line (the collapsed block's
    headline) so the thread still shows something rather than going blank."""
    no_comments = _HTML_COMMENT_RE.sub(" ", raw or "")
    body = " ".join(_DETAILS_RE.sub(" ", no_comments).split())
    if not body and (m := _SUMMARY_RE.search(no_comments)):
        summary = _HTML_TAG_RE.sub(" ", m.group(1))
        first = next((ln for ln in summary.splitlines() if ln.strip()), "")
        body = " ".join(first.split())
    return body


def _bounded(text: str, cap: int) -> str:
    return text if len(text) <= cap else text[:cap] + f"\n… (truncated at {cap} chars)"


def _bounded_body(header: str, body: str, body_max_chars: int) -> str:
    """Keep the body marker intact even when metadata alone exceeds the budget."""
    requested = max(0, min(body_max_chars, _MAX_BODY_CHARS))
    if requested:
        header = _bounded(header, _MAX_PR_CHARS)
        shown = min(len(body), requested)
    else:
        if len(header) + 2 + len(body) <= _MAX_PR_CHARS:
            return header + "\n\n" + body
        # Reserve the longest possible body marker before bounding metadata.
        reserve = len(f"\n[truncated: body shows {len(body)} of {len(body)} chars]") if body else 0
        metadata_marker = "\n… (metadata truncated)"
        header_cap = _MAX_PR_CHARS - 2 - reserve
        if len(header) > header_cap:
            header = header[: header_cap - len(metadata_marker)] + metadata_marker
        shown = min(len(body), max(0, _MAX_PR_CHARS - len(header) - 2 - reserve))
    result = header + "\n\n" + body[:shown]
    if shown < len(body):
        result += f"\n[truncated: body shows {shown} of {len(body)} chars]"
    return result


def is_status_context(check: dict) -> bool:
    return check.get("__typename") == "StatusContext" or ("state" in check and "status" not in check)


def classify_check(check: dict) -> str:
    """Shared classification for tool summaries and drawer checks."""
    if is_status_context(check):
        state = str(check.get("state") or "").upper()
        return "pass" if state == "SUCCESS" else "fail" if state in _CHECK_FAIL else "pending"
    status = str(check.get("status") or "").upper()
    conclusion = str(check.get("conclusion") or "").upper()
    if status and status != "COMPLETED":
        return "pending"
    if conclusion == "SUCCESS":
        return "pass"
    if conclusion in _CHECK_FAIL:
        return "fail"
    return "skipped" if conclusion in _CHECK_SKIP else "pending"


async def fetch_failure_log(repo: str, run_id: int) -> dict:
    """Fetch raw failed-step logs; callers choose their own presentation."""
    rc, out, serr = await run_gh(["run", "view", str(run_id), "--repo", repo, "--log-failed"], timeout=60)
    if err := check_gh_error(rc, serr, repo=repo):
        return {"error": err}
    return {"log": out}


def _summarize_checks(rollup) -> str:
    """``N pass / N fail / N pending (/ N skipped) — failing: a, b`` from a PR's
    statusCheckRollup; ``none`` when the commit has no checks."""
    items = dicts(rollup)
    if not items:
        return "none"
    counts = {"pass": 0, "fail": 0, "pending": 0, "skipped": 0}
    failing: list[str] = []
    for c in items:
        category = classify_check(c)
        counts[category] += 1
        if category == "fail":
            failing.append(str(c.get("name") or c.get("context") or "?"))
    n_pass, n_fail, n_pending, n_skip = (counts[k] for k in ("pass", "fail", "pending", "skipped"))
    parts = f"{n_pass} pass / {n_fail} fail / {n_pending} pending" + (f" / {n_skip} skipped" if n_skip else "")
    if failing:
        parts += " — failing: " + ", ".join(failing[:10]) + (" …" if len(failing) > 10 else "")
    return parts


def get_read_tools(default_repo="", repos=None, registry=None) -> list:
    """Build the read tools. ``default_repo`` (``owner/name``, or a zero-arg getter
    returning it — the live-config case) is used whenever a tool's ``repo`` arg is
    omitted, so an agent with one configured repo needn't repeat it. ``repos`` (a list
    or a getter) is the picker list, surfaced by ``github_status`` only — which also
    reports its result to the host's setup-gap seam through ``registry`` (optional)
    so the operator banner clears when the model's own check sees a recovery."""

    def _repos() -> list[str]:
        try:
            return list((repos() if callable(repos) else repos) or [])
        except Exception:  # noqa: BLE001
            return []

    @tool
    async def github_get_pr(number: int, repo: str = "", body_max_chars: int = 0) -> str:
        """Fetch one PR's merge-readiness picture: title, state, draft, author, branch, head sha (merge commit once merged), review decision, mergeability + merge state, checks summary (pass/fail/pending + failing names), reviews, changed files, body. body_max_chars: up to 60000; 0 = fit the 12000-char response budget. Never round-trip-edit a truncated body; refetch it in full first."""
        repo = resolve_repo(repo, default_repo) or ""
        if err := bad_repo(repo):
            return err
        fields = (
            "number,title,state,isDraft,author,body,additions,deletions,files,url,headRefName,baseRefName,"
            "reviewDecision,mergeable,mergeStateStatus,statusCheckRollup,reviews,latestReviews,headRefOid,mergeCommit"
        )
        rc, out, serr = await run_gh(["pr", "view", str(number), "--repo", repo, "--json", fields])
        checks_unreadable = False
        if rc != 0 and "statusCheckRollup" in serr:
            # A GitHub App token without workflow-run access makes `gh pr view` fail on the
            # whole JSON request. Retry without the field so the rest of the PR survives.
            fields = fields.replace(",statusCheckRollup", "")
            rc, out, serr = await run_gh(["pr", "view", str(number), "--repo", repo, "--json", fields])
            checks_unreadable = True
        if gh_err := check_gh_error(rc, serr, repo=repo):
            return gh_err
        d, perr = parse_json(out, dict)
        if perr:
            return perr
        files = ", ".join(str(f.get("path", "?")) for f in dicts(d.get("files"))[:20])
        draft = " (DRAFT)" if d.get("isDraft") else ""
        checks = "unreadable with this token" if checks_unreadable else _summarize_checks(d.get("statusCheckRollup"))
        reviews = dicts(d.get("reviews"))
        # `latestReviews` = ONE review per reviewer, their most recent — the set that
        # actually decides reviewDecision, so a dozen bot COMMENTED reviews can never
        # push a human's CHANGES_REQUESTED out of view. Older gh without the field (or
        # a PR with none) falls back to the NEWEST `reviews`, never the oldest.
        latest = dicts(d.get("latestReviews")) or reviews[-_MAX_REVIEWS:]
        review_lines = [
            f"  - {_login(r.get('author'))} "
            f"[{r.get('state') or '?'}]"
            + (f": {_one_line(str(r.get('body') or ''), 300)}" if str(r.get("body") or "").strip() else "")
            for r in latest[-_MAX_REVIEWS:]
        ]
        if len(reviews) > len(review_lines):
            review_lines.append(f"  … {len(reviews) - len(review_lines)} more review(s) (older / superseded)")
        # The squash/merge commit a merged PR landed as — what a release tags.
        mc = d.get("mergeCommit")
        merge_sha = str(mc.get("oid") or "") if isinstance(mc, dict) else ""
        merge_line = f"merge commit: {merge_sha}\n" if merge_sha else ""
        text = (
            f"PR #{d.get('number')} [{d.get('state')}]{draft} {d.get('title')}\n"
            f"branch: {d.get('headRefName', '?')} -> {d.get('baseRefName', '?')} | head: {d.get('headRefOid') or '?'}\n"
            f"{merge_line}"
            f"by {_login(d.get('author'))} | "
            f"+{d.get('additions', 0)}/-{d.get('deletions', 0)} | {d.get('url')}\n"
            f"review decision: {d.get('reviewDecision') or 'none yet'} | "
            f"mergeable: {d.get('mergeable') or '?'} | merge state: {d.get('mergeStateStatus') or '?'}\n"
            f"checks: {checks}\n"
            f"reviews ({len(reviews)}):" + ("\n" + "\n".join(review_lines) if review_lines else " none") + "\n"
            f"files: {files or '(none)'}"
        )
        return _bounded_body(text, str(d.get("body") or ""), body_max_chars)

    @tool
    async def github_get_issue(number: int, repo: str = "", body_max_chars: int = 0) -> str:
        """Fetch an issue: title, state, author, labels, body. body_max_chars: up to 60000; 0 = fit the 12000-char response budget. Never round-trip-edit a truncated body; refetch it in full first."""
        repo = resolve_repo(repo, default_repo) or ""
        if err := bad_repo(repo):
            return err
        rc, out, serr = await run_gh(
            ["issue", "view", str(number), "--repo", repo, "--json", "number,title,state,author,labels,body,url"]
        )
        if gh_err := check_gh_error(rc, serr, repo=repo):
            return gh_err
        d, perr = parse_json(out, dict)
        if perr:
            return perr
        labels = ", ".join(str(lbl.get("name", "")) for lbl in dicts(d.get("labels")))
        text = (
            f"Issue #{d.get('number')} [{d.get('state')}] {d.get('title')}\n"
            f"by {_login(d.get('author'))} | labels: {labels or '(none)'} | "
            f"{d.get('url')}"
        )
        return _bounded_body(text, str(d.get("body") or ""), body_max_chars)

    @tool
    async def github_list_issues(repo: str = "", state: str = "open", limit: int = 20) -> str:
        """List a repo's issues. state: open | closed | all; limit 1-50."""
        repo = resolve_repo(repo, default_repo) or ""
        if err := bad_repo(repo):
            return err
        if state not in ("open", "closed", "all"):
            return f"Error: state must be open|closed|all (got {state!r})."
        limit = max(1, min(int(limit), 50))
        rc, out, serr = await run_gh(
            [
                "issue",
                "list",
                "--repo",
                repo,
                "--state",
                state,
                "--limit",
                str(limit),
                "--json",
                "number,title,state,labels",
            ]
        )
        if gh_err := check_gh_error(rc, serr, repo=repo):
            return gh_err
        items, perr = parse_json(out, list)
        if perr:
            return perr
        items = dicts(items)
        if not items:
            return f"No {state} issues in {repo}."
        lines = [f"{len(items)} {state} issue(s) in {repo}:"]
        for it in items:
            labels = ",".join(str(lbl.get("name", "")) for lbl in dicts(it.get("labels")))
            lines.append(
                f"  #{it.get('number')} [{it.get('state')}] {it.get('title')}" + (f"  ({labels})" if labels else "")
            )
        return "\n".join(lines)

    @tool
    async def github_get_commit_diff(ref: str, repo: str = "", max_chars: int = 8000) -> str:
        """Fetch a commit's metadata + unified diff (ref: SHA or ref; diff cut at max_chars)."""
        repo = resolve_repo(repo, default_repo) or ""
        if err := bad_repo(repo):
            return err
        rc, out, serr = await run_gh(
            ["api", f"repos/{repo}/commits/{ref}", "-H", "Accept: application/vnd.github.diff"]
        )
        if gh_err := check_gh_error(rc, serr, repo=repo):
            return gh_err
        diff = out.strip()
        if not diff:
            return f"No diff for {repo}@{ref} (empty or merge commit)."
        if len(diff) > max_chars:
            diff = diff[:max_chars] + f"\n… (truncated at {max_chars} chars)"
        return f"Commit {repo}@{ref}:\n\n{diff}"

    @tool
    async def github_pr_diff(number: int, repo: str = "", max_chars: int = 12000) -> str:
        """Fetch a PR's full unified diff, for reviewing the change itself (cut at max_chars)."""
        repo = resolve_repo(repo, default_repo) or ""
        if err := bad_repo(repo):
            return err
        rc, out, serr = await run_gh(["pr", "diff", str(number), "--repo", repo])
        if gh_err := check_gh_error(rc, serr, repo=repo):
            return gh_err
        diff = out.strip()
        if not diff:
            return f"No diff for {repo}#{number} (empty PR or diff unavailable)."
        if len(diff) > max_chars:
            diff = diff[:max_chars] + f"\n… (truncated at {max_chars} chars)"
        return f"PR {repo}#{number} diff:\n\n{diff}"

    @tool
    async def github_ci_runs(repo: str = "", branch: str = "", limit: int = 15) -> str:
        """List recent GitHub Actions runs (optional branch filter; limit up to 50) for CI triage. Pass a failing run's id to github_run_failure."""
        repo = resolve_repo(repo, default_repo) or ""
        if err := bad_repo(repo):
            return err
        args = [
            "run",
            "list",
            "--repo",
            repo,
            "--limit",
            str(max(1, min(int(limit), 50))),
            "--json",
            "databaseId,name,status,conclusion,headBranch,event,createdAt,url",
        ]
        if branch.strip():
            args += ["--branch", branch.strip()]
        rc, out, serr = await run_gh(args)
        if gh_err := check_gh_error(rc, serr, repo=repo):
            return gh_err
        runs, perr = parse_json(out, list)
        if perr:
            return perr
        runs = dicts(runs)
        if not runs:
            return f"No recent runs for {repo}" + (f" on {branch}" if branch.strip() else "")
        lines = [
            f"#{r.get('databaseId')} [{r.get('conclusion') or r.get('status')}] "
            f"{r.get('name')} ({r.get('headBranch')} · {r.get('event')}) — {r.get('url')}"
            for r in runs
        ]
        return f"{repo} — {len(runs)} recent run(s):\n" + "\n".join(lines)

    @tool
    async def github_run_failure(
        run_id: int, repo: str = "", max_lines: int = 40, context: int = 5, grep: str = ""
    ) -> str:
        """Explain why an Actions run failed: error lines plus context preceding lines (default 5, clamped 0..20); optional case-insensitive regex grep replaces the error filter. run_id = databaseId from github_ci_runs; max_lines clamped 5..80, keeping the latest lines."""
        repo = resolve_repo(repo, default_repo) or ""
        if err := bad_repo(repo):
            return err
        cap = max(5, min(int(max_lines), 80))
        context = max(0, min(int(context), 20))
        try:
            pattern = re.compile(grep, re.IGNORECASE) if grep else _CI_ERR_RE
        except re.error as exc:
            return f"Error: invalid grep regex: {exc}"
        result = await fetch_failure_log(repo, run_id)
        if "error" in result:
            return result["error"]
        out = result["log"]
        raw = [ln.rstrip() for ln in out.splitlines() if ln.strip()]
        messages = [ln.split("\t")[-1] for ln in raw]
        selected: set[int] = set()
        for i, msg in enumerate(messages):
            if pattern.search(msg):
                selected.update(range(max(0, i - context), i + 1))
        seen: set = set()
        uniq: list[str] = []
        for i in sorted(selected):
            msg = messages[i]
            key = msg[:120]
            if key not in seen:
                seen.add(key)
                uniq.append(msg[:200])
        if grep and not selected:
            return f"Run {run_id} in {repo}: no failed-step log lines matched grep."
        picked = uniq[-cap:] if uniq else [msg[:200] for msg in messages[-cap:]]
        if not picked:
            return f"Run {run_id} in {repo}: no failed-step log lines (run may not have failed, or its logs expired)."
        return f"{repo} run {run_id} — failure log ({len(picked)} line(s)):\n" + "\n".join(picked)

    # ── Repo-content readers — what lets an agent research ANY repo over `gh` without
    # registering an fs project per repo. ───────────────────────────────────────────
    @tool
    async def github_read_file(path: str, repo: str = "", ref: str = "", start_line: int = 1, end_line: int = 0) -> str:
        """Read a file from a repo at ref (empty = default branch), whole or start_line..end_line (1-based, inclusive; end_line 0 = to the end). Output capped at 20000 chars per call: a longer read is cut at a LINE boundary (the file isn't broken there) and ends with a footer like `… [truncated: showed lines 1-540 of 870 (20000-char cap); continue with start_line=541]`. Page on with start_line; don't guess the rest or read another version. Directory: github_repo_contents; a file as it is in a PR: github_read_pr_file."""
        repo = resolve_repo(repo, default_repo) or ""
        if err := bad_repo(repo):
            return err
        if err := _bad_line_range(start_line, end_line):
            return err
        # `--method GET` is load-bearing: `gh api` switches to POST as soon as a `-f` field is
        # added, and POST /contents/{path} is a 404 on GitHub — every ref-pinned read failed
        # (pr-reviewer-plugin#118). With GET, gh sends the fields as query params (?ref=…).
        args = [
            "api",
            "--method",
            "GET",
            f"repos/{repo}/contents/{path}",
            "-H",
            "Accept: application/vnd.github.raw+json",
        ]
        if ref.strip():
            args += ["-f", f"ref={ref}"]
        rc, out, serr = await run_gh(args)
        if gh_err := check_gh_error(rc, serr, repo=repo):
            if error_kind(rc, serr) == "not_found" and (hint := await _missing_path_hint(repo, path, ref)):
                return hint
            return gh_err
        # The contents API always returns the WHOLE file; the range is sliced here.
        return _render_file(out, start_line, end_line, path=path)[1]

    @tool
    async def github_read_pr_file(
        number: int, path: str, repo: str = "", start_line: int = 1, end_line: int = 0
    ) -> str:
        """Read a file as it is IN a pull request, at the PR's head (resolved from the number, so no ref to get wrong; includes files the PR adds). Use for every code-context read while reviewing a PR. start_line/end_line: 1-based, inclusive; end_line 0 = to the end. Output capped at 20000 chars per call, cut at a LINE boundary with a footer ending `continue with start_line=N`; page on, don't guess the rest or read the base version."""
        repo = resolve_repo(repo, default_repo) or ""
        if err := bad_repo(repo):
            return err
        if err := _bad_line_range(start_line, end_line):
            return err
        # The ref is resolved HERE, from the PR — never supplied by the caller. A
        # model that omits (or mistypes) a ref on a plain read silently gets the
        # DEFAULT branch, i.e. the pre-PR file: it then "confirms" that symbols the
        # PR adds don't exist, which reads as a blocker finding on correct code.
        rc, out, serr = await run_gh(["api", f"repos/{repo}/pulls/{number}", "--jq", ".head.sha"])
        if gh_err := check_gh_error(rc, serr, repo=repo):
            return gh_err
        head = out.strip()
        if not head:
            return f"Error: could not resolve the head SHA for {repo}#{number}."
        rc, out, serr = await run_gh(
            [
                "api",
                "--method",
                "GET",  # a `-f` field makes gh default to POST, a 404 here (#118)
                f"repos/{repo}/contents/{path}",
                "-H",
                "Accept: application/vnd.github.raw+json",
                "-f",
                f"ref={head}",
            ]
        )
        if gh_err := check_gh_error(rc, serr, repo=repo):
            # Fail LOUD, never fall back to the default branch: a silent fallback is
            # exactly the bug this tool exists to prevent.
            if error_kind(rc, serr) == "not_found" and (hint := await _missing_path_hint(repo, path, head)):
                gh_err = hint
            return f"Error reading {path} at {repo}#{number} head {head[:12]}: {gh_err}"
        ok, out = _render_file(out, start_line, end_line, path=f"{path} at {repo}#{number} head {head[:12]}")
        if not ok:  # a start_line past EOF — the error alone, no content header over it
            return out
        return f"{path} @ {repo}#{number} head {head[:12]}:\n\n{out}"

    @tool
    async def github_path_exists(path: str, repo: str = "", ref: str = "") -> str:
        """Check whether a path (file or dir) exists in a repo at ref (empty = default branch); the repo may differ from the PR under review. Grounds review claims about things outside a diff (cross-repo COPY --from path, workspace package, action ref). EXISTS = the assumption holds, don't invent a problem; MISSING = really absent, that's the finding; a tool error = UNVERIFIED, report a Gap, never a severity."""
        repo = resolve_repo(repo, default_repo) or ""
        if err := bad_repo(repo):
            return err
        if not path.strip():
            return "Error: `path` is empty."
        clean = path.strip().strip("/")
        args = ["api", "--method", "GET", f"repos/{repo}/contents/{clean}"]  # GET: see github_read_file
        if ref.strip():
            args += ["-f", f"ref={ref.strip()}"]
        rc, out, serr = await run_gh(args)
        if rc == 0:
            return f"EXISTS: {repo}/{clean}" + (f" @ {ref.strip()}" if ref.strip() else "")
        # Classify FIRST: an auth / rate-limit / missing-binary failure is UNVERIFIED
        # (the classified error), never a MISSING verdict. Only a real 404 is MISSING —
        # and a 404 can also mean the repo itself is inaccessible to this token.
        kind = error_kind(rc, serr or out)
        if kind == "not_found":
            return (
                f"MISSING: {repo}/{clean}"
                + (f" @ {ref.strip()}" if ref.strip() else "")
                + " — the path does not exist (or the repo is inaccessible to this token; HTTP 404)."
            )
        return (
            check_gh_error(rc, serr or out, repo=repo)
            or f"Error (gh exit {rc}): could not verify {repo}/{clean} — treat as UNVERIFIED (a Gap, not a finding)."
        )

    @tool
    async def github_repo_contents(repo: str = "", path: str = "", ref: str = "") -> str:
        """List the files + dirs at a path in a repo (default: root) at ref (empty = default branch)."""
        repo = resolve_repo(repo, default_repo) or ""
        if err := bad_repo(repo):
            return err
        # GET explicitly — a `-f ref=` field would otherwise make gh send POST (see github_read_file).
        args = ["api", "--method", "GET", f"repos/{repo}/contents/{path}" if path else f"repos/{repo}/contents"]
        if ref.strip():
            args += ["-f", f"ref={ref}"]
        rc, out, serr = await run_gh(args)
        if gh_err := check_gh_error(rc, serr, repo=repo):
            return gh_err
        items, perr = parse_json(out, (dict, list))
        if perr:
            return perr
        # The contents API returns a LIST for a directory but a single OBJECT for a
        # file (or symlink/submodule). Iterating the object raised AttributeError
        # through the tool layer and killed the whole agent turn — say what it is.
        if isinstance(items, dict):
            kind = items.get("type") or "file"
            return f"Error: '{path or '.'}' is a {kind}, not a directory — use github_read_file to read it."
        items = dicts(items)
        if not items:
            return f"No contents in {repo}/{path or '.'}."
        type_map = {"file": "FILE", "dir": "DIR ", "symlink": "LINK", "submodule": "SUB "}
        lines = [f"{repo}/{path or '.'} — {len(items)} item(s):"]
        for entry in items:
            etype = entry.get("type", "")
            t = type_map.get(etype, (etype or "?").upper())[:4]
            size = "0" if etype == "dir" else str(entry.get("size", 0))
            lines.append(f"{t:4s} {size:>8s}  {entry.get('name', '?')}  ({entry.get('path', '')})")
        return "\n".join(lines)

    @tool
    async def github_list_prs(repo: str = "", state: str = "open", limit: int = 30) -> str:
        """List PRs, one row each: number, title, author, state, draft, branch, review decision, merge state. state: open | closed | merged | all; limit 1-100. One PR in full: github_get_pr."""
        from .api import fetch_prs

        repo = resolve_repo(repo, default_repo) or ""
        if err := bad_repo(repo):
            return err
        try:
            capped = max(1, min(int(limit), 100))
        except (TypeError, ValueError):
            capped = 30
        res = await fetch_prs(repo, state, capped)
        if res.get("error"):
            return str(res["error"])
        items = dicts(res.get("items"))
        if not items:
            return f"No {state} pull requests in {repo}."
        lines = [f"{len(items)} {state} pull request(s) in {repo}:"]
        for it in items:
            author = _login(it.get("author"))
            flags = [
                x
                for x in (("draft" if it.get("isDraft") else ""), it.get("reviewDecision"), it.get("mergeStateStatus"))
                if x
            ]
            lines.append(
                f"  #{it.get('number')} [{it.get('state')}] {it.get('title')} — {author} | "
                f"{it.get('headRefName', '?')} -> {it.get('baseRefName', '?')}"
                + (f" | {', '.join(str(f) for f in flags)}" if flags else "")
                + f" | {it.get('url')}"
            )
        return "\n".join(lines)

    @tool
    async def github_issue_comments(number: int, repo: str = "", limit: int = 30) -> str:
        """Read the comment thread on an issue or PR: author, date, body; the newest `limit` (1-100) in chronological order. Catch up here before replying or deciding."""
        repo = resolve_repo(repo, default_repo) or ""
        if err := bad_repo(repo):
            return err
        try:
            capped = max(1, min(int(limit), 100))
        except (TypeError, ValueError):
            capped = 30
        rc, out, serr = await run_gh(["issue", "view", str(number), "--repo", repo, "--json", "comments"])
        if gh_err := check_gh_error(rc, serr, repo=repo):
            return gh_err
        d, perr = parse_json(out, dict)
        if perr:
            return perr
        comments = dicts(d.get("comments"))
        if not comments:
            return f"No comments on {repo}#{number}."
        shown = comments[-capped:]
        head = f"{len(comments)} comment(s) on {repo}#{number}" + (
            f" — showing the last {len(shown)}" if len(shown) < len(comments) else ""
        )
        lines = [head + ":"]
        for c in shown:
            author = _login(c.get("author"))
            body = " ".join(str(c.get("body") or "").split())
            if len(body) > _MAX_COMMENT_CHARS:
                body = body[: _MAX_COMMENT_CHARS - 1] + "…"
            lines.append(f"--- {author} · {c.get('createdAt') or '?'}\n{body or '(empty)'}")
        return _bounded("\n".join(lines), _MAX_PR_CHARS)

    @tool
    async def github_review_threads(
        number: int, repo: str = "", include_resolved: bool = False, body_max_chars: int = 1000
    ) -> str:
        """List a PR's inline review THREADS (resolvable line comments, e.g. CodeRabbit's) with the thread ids github_reply_thread / github_resolve_thread take; unresolved only unless include_resolved. Each thread's first comment is stripped of HTML-comment / <details> boilerplate then capped at body_max_chars (clamped 200..8000, default 1000). Unresolved threads keep the PR's QA check from clearing, so after a fix round read, answer and resolve each."""
        repo = resolve_repo(repo, default_repo) or ""
        if err := bad_repo(repo):
            return err
        owner, name = repo.split("/", 1)
        query = (
            "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){"
            "pullRequest(number:$number){reviewThreads(first:100){nodes{id isResolved isOutdated path line "
            "comments(first:1){totalCount nodes{author{login} body url}}}}}}}"
        )
        rc, out, serr = await run_gh(
            [
                "api",
                "graphql",
                "-f",
                f"query={query}",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
                "-F",
                f"number={int(number)}",
            ]
        )
        if gh_err := check_gh_error(rc, serr, repo=repo):
            return gh_err
        d, perr = parse_json(out, dict)
        if perr:
            return perr
        pr = ((d.get("data") or {}).get("repository") or {}).get("pullRequest")
        if not isinstance(pr, dict):
            return f"Error: {repo}#{number} is not a pull request (or isn't visible to this token)."
        threads = dicts((pr.get("reviewThreads") or {}).get("nodes"))
        shown = [t for t in threads if include_resolved or not t.get("isResolved")]
        if not shown:
            return f"No {'' if include_resolved else 'unresolved '}review threads on {repo}#{number}."
        open_n = sum(1 for t in threads if not t.get("isResolved"))
        try:
            body_cap = max(200, min(int(body_max_chars), 8000))
        except (TypeError, ValueError):
            body_cap = _MAX_COMMENT_CHARS
        lines = [f"{open_n} unresolved of {len(threads)} review thread(s) on {repo}#{number}:"]
        for t in shown:
            first = (dicts((t.get("comments") or {}).get("nodes")) or [{}])[0]
            body = _strip_review_boilerplate(str(first.get("body") or ""))
            if len(body) > body_cap:
                body = body[: body_cap - 1] + "…"
            where = f"{t.get('path') or '?'}:{t.get('line') or '?'}"
            state = "resolved" if t.get("isResolved") else ("outdated" if t.get("isOutdated") else "open")
            replies = int(((t.get("comments") or {}).get("totalCount") or 1)) - 1
            lines.append(
                f"--- {t.get('id')} [{state}] {where} · {_login(first.get('author'))}"
                + (f" · {replies} repl{'y' if replies == 1 else 'ies'}" if replies > 0 else "")
                + f"\n{body or '(empty)'}"
            )
        return _bounded("\n".join(lines), _MAX_PR_CHARS)

    @tool
    async def github_search_issues(query: str, repo: str = "", state: str = "open", limit: int = 20) -> str:
        """Search a repo's issues (GitHub search syntax, e.g. `"default_repo" label:bug`); returns number, state, title, URL. DEDUPE BEFORE FILING: search the gist before github_create_issue and reference or reopen a match instead. state: open | closed | all; limit 1-100."""
        repo = resolve_repo(repo, default_repo) or ""
        if err := bad_repo(repo):
            return err
        if not (query or "").strip():
            return "Error: `query` is empty — say what you're looking for."
        if state not in ("open", "closed", "all"):
            return f"Error: state must be open|closed|all (got {state!r})."
        try:
            capped = max(1, min(int(limit), 100))
        except (TypeError, ValueError):
            capped = 20
        # Flags first, the query LAST after `--`: a query starting with a qualifier
        # like `-label:bug` is otherwise parsed as an unknown shorthand flag (verified
        # live against gh 2.92 — with `--` it works).
        args = ["search", "issues", "--repo", repo, "--limit", str(capped), "--json", "number,title,state,url"]
        if state != "all":  # gh's --state is open|closed only; "all" = no filter
            args += ["--state", state]
        args += ["--", query.strip()]
        rc, out, serr = await run_gh(args)
        if gh_err := check_gh_error(rc, serr, repo=repo):
            return gh_err
        items, perr = parse_json(out or "[]", list)
        if perr:
            return perr
        items = dicts(items)
        if not items:
            return f"No {state} issues in {repo} match {query.strip()!r} — nothing to dedupe against."
        lines = [f"{len(items)} {state} issue(s) in {repo} matching {query.strip()!r}:"]
        for it in items:
            lines.append(f"  #{it.get('number')} [{it.get('state')}] {it.get('title')} — {it.get('url')}")
        return "\n".join(lines)

    @tool
    async def github_status() -> str:
        """Check that gh is installed + authenticated (as whom) and which repo the github_* tools default to; their `repo` arg is owner/name, omit it for that default. Call FIRST when a github_* tool returns an auth / not-found / CLI error, or on a fresh machine: it says what the operator must fix (install gh, `gh auth login`, or a token in Settings ▸ GitHub)."""
        from .status import compute_and_report, summarize_status

        # The getters may parse git remotes (blocking, cached) — off the event loop.
        default, picker = await asyncio.to_thread(lambda: (current_default(default_repo), _repos()))
        st = await compute_and_report(registry, default, picker)
        text = summarize_status(st)
        if bad := default_repo_error(default):
            text += f" NOTE: {bad}"
        # Inside a job that scoped its own default (#72) the tools resolve an omitted `repo` to
        # THAT repo, not the configured one — say so, or the model is told the wrong default.
        # The operator banner (`compute_and_report` above) keeps the configured default.
        if (scoped := scoped_default()) and scoped != default:
            text += f" In this job the github_* tools default to {scoped} (configured default: {default or 'none'})."
        return text

    return [
        github_get_pr,
        github_get_issue,
        github_list_issues,
        github_get_commit_diff,
        github_pr_diff,
        github_path_exists,
        github_ci_runs,
        github_run_failure,
        github_read_file,
        github_read_pr_file,
        github_repo_contents,
        github_list_prs,
        github_issue_comments,
        github_review_threads,
        github_search_issues,
        github_status,
    ]
