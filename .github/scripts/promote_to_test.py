#!/usr/bin/env python3
"""Promotion gate between `dev` and `test`.

Verifies three invariants before fast-forwarding `test` to `dev`:
  1. Every required check is green on the `dev` head.
  2. Every code commit has a complete automated review (airforce-review-bot
     passing check on the commit/merged PR head, or pre-cutover legacy bot review).
  3. No high-severity legacy finding remains unanswered.

When the gate holds, it records the reason in a single self-closing issue instead
of failing the workflow run.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit

CODE = (
    ".rs", ".ts", ".tsx", ".js", ".mjs", ".py", ".sql", ".toml",
    ".yml", ".yaml", ".json", ".dart", ".sh", ".css", ".kt", ".kts",
    ".swift", ".jsx", ".cjs", ".lean",
)
SEP = "\x1f"
REVIEW_BOT = "github-actions[bot]"
TRUSTED_BOTS = ("github-actions[bot]", "dependabot[bot]")
SUBMITTED_REVIEW_STATES = {"COMMENTED", "APPROVED", "CHANGES_REQUESTED"}

_LINK_NEXT = re.compile(r'<([^>]+)>;\s*rel="next"')
_AIRFORCE_EXT_ID_RE = re.compile(r"^(\d+):(\d+):(\d+)(:pub)?$")
HIGH_ROW = re.compile(
    r"^\|\s*(\d+)\s*\|[^|\n]*\|[^|\n]*\|\s*(?:high|hoch)\s*\|",
    re.I | re.M,
)
# Explicit opt-in syntax for per-finding acknowledgments (`#erledigt finding #1`,
# `#fehlalarm finding #2, finding #3`). Bare `#erledigt` / `#fehlalarm` — including
# prose reasons starting with a number such as `#fehlalarm 404 is expected here` —
# preserves the legacy review-level acknowledgment behavior. When `finding #` is
# present, malformed IDs (such as `#0` or `#abc`) are rejected rather than falling
# back to a bare review-wide acknowledgment.
ANSWER = re.compile(r"#(?:erledigt|fehlalarm)(?![A-Za-z0-9_])", re.I)
_FINDING_OPT_IN = re.compile(r"^[ \t,]+finding[ \t]+#", re.I)
_FINDING_PREFIX = re.compile(r"^[ \t,]+finding[ \t]+", re.I)

_GH_CONN: list[http.client.HTTPSConnection | None] = [None]


def _gh_headers(token: str) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "airforce-promote-to-test",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    return headers


def git(*args: str, check: bool = True) -> str | None:
    res = subprocess.run(["git", *args], capture_output=True, text=True)
    if res.returncode != 0:
        if check:
            print(
                "git %s: %s" % (" ".join(args), res.stderr.strip()[:200]),
                file=sys.stderr,
            )
        return None
    return res.stdout.strip()


def _gh_get_page(req_path: str, headers: dict[str, str] | None = None) -> tuple[int, bytes, str]:
    req_headers = headers if headers is not None else _gh_headers(os.environ.get("GH_TOKEN") or "")
    last_err = ""
    for attempt in range(3):
        cur_path = req_path
        try:
            for _hop in range(6):
                conn = _GH_CONN[0]
                if conn is None:
                    conn = http.client.HTTPSConnection("api.github.com", timeout=30)
                    _GH_CONN[0] = conn
                conn.request("GET", cur_path, headers=req_headers)
                resp = conn.getresponse()
                body = resp.read()
                status = resp.status
                link = resp.getheader("Link") or ""
                if status in (301, 302, 307, 308):
                    loc = resp.getheader("Location") or ""
                    parts = urlsplit(loc)
                    if parts.scheme or parts.netloc:
                        if parts.scheme != "https" or parts.netloc != "api.github.com":
                            return status, b"unexpected redirect host", ""
                        cur_path = (parts.path or "/") + (("?" + parts.query) if parts.query else "")
                    elif loc.startswith("/"):
                        cur_path = loc
                    else:
                        return status, b"unexpected relative redirect", ""
                    continue
                if 200 <= status < 300:
                    return status, body, link
                last_err = "HTTP %d: %s" % (status, body.decode("utf-8", "replace").strip()[:240])
                if status >= 500 and attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
                    break
                return status, body, link
            else:
                return 310, b"too many redirects", ""
        except (http.client.HTTPException, OSError) as exc:
            last_err = "%s: %s" % (type(exc).__name__, exc)
            try:
                if _GH_CONN[0] is not None:
                    _GH_CONN[0].close()
            except Exception:
                pass
            _GH_CONN[0] = None
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))
                continue
    return 0, last_err.encode("utf-8"), ""


def gh_json(path: str, *extra: str, loud: bool = False):
    paginate = "--paginate" in extra
    slurp = "--slurp" in extra
    req_path = path if path.startswith("/") else "/" + path
    pages = []
    while True:
        status, body, link = _gh_get_page(req_path)
        if not (200 <= status < 300):
            if loud:
                print(
                    "::error::gh api %s -> HTTP %s %s"
                    % (path, status, body.decode("utf-8", "replace").strip()[:300])
                )
            return None
        try:
            parsed = json.loads(body.decode("utf-8"))
        except Exception:
            if loud:
                print("::error::gh api %s did not return JSON" % path)
            return None
        if not paginate:
            return parsed
        pages.append(parsed)
        match = _LINK_NEXT.search(link)
        if not match:
            break
        parts = urlsplit(match.group(1))
        if parts.scheme != "https" or parts.netloc != "api.github.com":
            if loud:
                print("::error::gh api %s returned unexpected next host %s" % (path, parts.netloc))
            return None
        req_path = parts.path + (("?" + parts.query) if parts.query else "")
    if slurp:
        return pages
    return [item for page in pages for item in (page if isinstance(page, list) else [page])]


def complete_review_markers(sha: str) -> tuple[str, str]:
    return (
        f"<!-- airforce-review {sha} -->",
        f"<!-- airforce-review-push {sha} -->",
    )


def incomplete_review_markers(sha: str) -> tuple[str, str, str]:
    return (
        f"<!-- airforce-incomplete-review {sha} -->",
        f"<!-- airforce-incomplete-review-push {sha} -->",
        f"<!-- airforce-review-push-unvollstaendig {sha} -->",
    )


def legacy_review_incomplete(body: str) -> bool:
    notices = (
        r"^_not reviewed - the wall-clock cap was reached:",
        r"^_nicht beurteilt, weil die zeitkappe erreicht war:",
        r"^_nicht beurteilt, weil ueber dem 160k-budget:",
        r"^_die vorher-marke dieses pushes war nicht abrufbar ",
        r"^> \*\*the model answer was not usable json\.\*\*",
        r"^> \*\*die modellantwort war kein verwertbares json\.\*\*",
        r"^> \*\*the review is incomplete\.\*\*",
        r"^> \*\*die durchsicht ist unvollstaendig\.\*\*",
    )
    return any(re.search(notice, body or "", re.I | re.M) for notice in notices)


def review_is_complete(body: str, sha: str) -> bool:
    text = body or ""
    if legacy_review_incomplete(text):
        return False
    lines = text.splitlines()
    if any(marker in lines for marker in incomplete_review_markers(sha)):
        return False
    return any(marker in lines for marker in complete_review_markers(sha))


def is_complete_bot_entry(entry: dict, sha: str) -> bool:
    user = entry.get("user") or {}
    return (
        user.get("type") == "Bot"
        and user.get("login") == REVIEW_BOT
        and review_is_complete(entry.get("body") or "", sha)
    )


def is_complete_bot_comment(comment: dict, sha: str) -> bool:
    return is_complete_bot_entry(comment, sha)


def is_complete_bot_review(review: dict, sha: str) -> bool:
    return (
        str(review.get("state") or "").upper() in SUBMITTED_REVIEW_STATES
        and is_complete_bot_entry(review, sha)
    )


def high_finding_count(body: str) -> int:
    text = body or ""
    machine = re.findall(
        r"^<!-- airforce-schwere hoch=(\d+) mittel=(\d+) -->$",
        text,
        re.M,
    )
    visible = len(re.findall(r"\|\s*(?:high|hoch)\s*\|", text, re.I))
    marked = max((int(high) for high, _ in machine), default=0)
    return max(marked, visible)


def high_finding_numbers(body: str) -> set[int]:
    count = high_finding_count(body)
    numbers = {int(n) for n in HIGH_ROW.findall(body or "")}
    if len(numbers) != count:
        numbers = set(range(1, count + 1))
    return numbers


def answered_numbers(text: str) -> tuple[set[int], bool]:
    named: set[int] = set()
    bare = False
    src = text or ""
    for match in ANSWER.finditer(src):
        tail = src[match.end():]
        rest = tail.splitlines()[0] if tail else ""
        if not _FINDING_OPT_IN.match(rest):
            bare = True
            continue
        prefix_match = _FINDING_PREFIX.match(rest)
        assert prefix_match is not None
        pos = prefix_match.end()
        parsed: set[int] = set()
        valid = True
        first = True
        while pos < len(rest):
            if first:
                token_match = re.match(r"#([^\s,;:.]+)", rest[pos:])
                first = False
            else:
                token_match = re.match(
                    r"[ \t]*,[ \t]*(?:finding[ \t]+)?#([^\s,;:.]+)",
                    rest[pos:],
                    re.I,
                )
                if token_match is None:
                    if re.match(r"^[ \t]*,[ \t]*(?:finding\b|#|\d)", rest[pos:], re.I):
                        valid = False
                    break
            if token_match is None:
                valid = False
                break
            token = token_match.group(1)
            if not re.fullmatch(r"[1-9]\d*", token):
                valid = False
                break
            parsed.add(int(token))
            pos += token_match.end()
        if valid and parsed:
            named |= parsed
    return named, bare


def open_high_findings(required: set[int], answers: list[tuple[set[int], bool]]) -> set[int]:
    closed: set[int] = set()
    for named, bare in answers:
        closed |= named
        if bare:
            closed |= required
    return required - closed


def _entry_order_key(entry: dict) -> tuple[str, int]:
    return (entry.get("created_at") or "", int(entry.get("id") or 0))


def is_incomplete_bot_entry(entry: dict, sha: str) -> bool:
    user = entry.get("user") or {}
    if user.get("type") != "Bot" or user.get("login") != REVIEW_BOT:
        return False
    text = entry.get("body") or ""
    lines = text.splitlines()
    has_incomplete = any(marker in lines for marker in incomplete_review_markers(sha)) or legacy_review_incomplete(text)
    has_complete = any(marker in lines for marker in complete_review_markers(sha))
    return has_incomplete and (has_complete or any(marker in lines for marker in incomplete_review_markers(sha)))


def filter_latest_legacy_attempts(complete_entries: list[dict], incomplete_entries: list[dict]) -> list[dict]:
    """Fail closed if a newer incomplete legacy attempt supersedes the newest complete review."""
    if not complete_entries or not incomplete_entries:
        return complete_entries
    newest_complete = max((_entry_order_key(e) for e in complete_entries), default=("", 0))
    newest_incomplete = max((_entry_order_key(e) for e in incomplete_entries), default=("", 0))
    if newest_incomplete >= newest_complete:
        return []
    return complete_entries


def normal_merge_review_head(
    pull: dict,
    sha: str,
    candidate_shas: set[str],
    run_git=git,
) -> str | None:
    """Return the reviewed PR head only for a proven normal merge into dev.

    A review at that head covers the complete PR diff, but must not become
    generic evidence for every commit merely associated with a PR. The merge
    graph proves both the exact reviewed state and that the commit was
    introduced into dev by this PR.
    """
    if not pull.get("merged_at") or (pull.get("base") or {}).get("ref") != "dev":
        return None
    merge_sha = pull.get("merge_commit_sha") or ""
    if not merge_sha or merge_sha not in candidate_shas:
        return None
    merge_line = (run_git("rev-list", "--parents", "-1", merge_sha) or "").split()
    if len(merge_line) != 3 or merge_line[0] != merge_sha:
        return None
    first_parent, review_head = merge_line[1:]
    if (pull.get("head") or {}).get("sha") != review_head:
        return None
    introduced = set((run_git("rev-list", "%s..%s" % (first_parent, review_head)) or "").splitlines())
    return review_head if sha in introduced else None


def prefer_exact_review_evidence(exact: list[dict], fallback: list[dict]) -> list[dict]:
    """A later PR-head review must never hide exact commit evidence."""
    return list(exact) if exact else list(fallback)


def latest_finding_evidence(exact: list[dict], fallback: list[dict]) -> list[dict]:
    """Keep the latest completed verdict independently for exact and per fallback head."""
    selected: list[dict] = []
    if exact:
        selected.append(max(exact, key=_entry_order_key))
    fallback_by_head: dict[str, list[dict]] = {}
    for item in fallback:
        head = item.get("review_head") or ""
        fallback_by_head.setdefault(head, []).append(item)
    for group in fallback_by_head.values():
        selected.append(max(group, key=_entry_order_key))
    return selected


def evaluate_legacy_coverage(
    exact_found: list[dict],
    exact_incomplete: list[dict],
    fallback_found: list[dict],
    fallback_incomplete: list[dict],
) -> bool:
    """Return True when legacy reviews provide valid coverage not superseded by an incomplete rerun."""
    if exact_found or exact_incomplete:
        return bool(filter_latest_legacy_attempts(exact_found, exact_incomplete))
    if fallback_found or fallback_incomplete:
        by_head_complete: dict[str, list[dict]] = {}
        by_head_incomplete: dict[str, list[dict]] = {}
        for item in fallback_found:
            by_head_complete.setdefault(item.get("review_head") or "", []).append(item)
        for item in fallback_incomplete:
            by_head_incomplete.setdefault(item.get("review_head") or "", []).append(item)
        for head in set(by_head_complete) | set(by_head_incomplete):
            if filter_latest_legacy_attempts(
                by_head_complete.get(head, []),
                by_head_incomplete.get(head, []),
            ):
                return True
        return False
    return False


def response_comment_heads(evidence: list[dict], sha: str) -> list[str]:
    """Commit heads whose fallback reviews may carry response comments."""
    return list(
        dict.fromkeys(
            item["review_head"]
            for item in evidence
            if item.get("review_head") and item.get("review_head") != sha
        )
    )


def review_response_sha(evidence: dict, sha: str) -> str:
    """Name the exact commit where a finding response belongs."""
    return evidence.get("review_head") or sha


def response_comments_for_evidence(
    evidence: dict,
    sha: str,
    commit_comments: list[dict],
    pr_comments: list[dict],
    head_comments: dict[str, list[dict]],
) -> list[dict]:
    """Keep exact-commit and fallback-head response comments disjoint."""
    comments = list(pr_comments)
    review_head = evidence.get("review_head")
    if review_head and review_head != sha:
        comments += list(head_comments.get(review_head, []))
    else:
        comments += list(commit_comments)
    return comments


def reviews_with_open_high(found, answers_for, deferred_for, *, allow_out_of_scope: bool = False):
    result = []
    for review in sorted(found, key=_entry_order_key):
        body = review.get("body") or ""
        if not high_finding_count(body):
            continue
        answers = answers_for(review)
        still_open = open_high_findings(high_finding_numbers(body), answers)
        deferred = (still_open & set(deferred_for(review))) if allow_out_of_scope else set()
        if still_open:
            result.append((review, sorted(still_open - deferred), sorted(deferred)))
    return result


def out_of_scope_answers(text: str) -> dict[int, set[int]]:
    """Explicit numbered deferrals, never bare markers or quoted examples."""
    pattern = re.compile(
        r"^ {0,3}#outofscope[ \t]+([1-9]\d*(?:[ \t]*,[ \t]*[1-9]\d*)*)"
        r"[ \t]+->[ \t]+#([1-9]\d*)[ \t]*:[ \t]*(\S[^\r\n]*)$",
        re.I,
    )
    answers: dict[int, set[int]] = {}
    fence = None
    for line in (text or "").splitlines():
        mark = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence:
            if (
                mark
                and mark[1][0] == fence[0]
                and len(mark[1]) >= fence[1]
                and not mark[2].strip()
            ):
                fence = None
            continue
        if mark:
            fence = (mark[1][0], len(mark[1]))
            continue
        match = pattern.fullmatch(line)
        if match:
            ticket = int(match[2])
            for number in match[1].split(","):
                answers.setdefault(int(number), set()).add(ticket)
    return answers


def verified_out_of_scope(comments, lookup_issue):
    """Only call with fresh comments from authors whose write rights passed."""
    tickets: dict[int, bool] = {}
    accepted: dict[int, set[int]] = {}
    for comment in comments:
        for number, references in out_of_scope_answers(comment.get("body")).items():
            for ticket in references:
                if ticket not in tickets:
                    issue = lookup_issue(ticket)
                    tickets[ticket] = (
                        isinstance(issue, dict)
                        and issue.get("number") == ticket
                        and issue.get("state") == "open"
                        and "pull_request" not in issue
                    )
                if tickets[ticket]:
                    accepted.setdefault(number, set()).add(ticket)
    return accepted


def airforce_standing_verdict(bot_runs, pr_num=None) -> str:
    if bot_runs is None:
        return "blocked"
    if not bot_runs:
        return "missing"
    if pr_num is not None:
        want_pr = str(pr_num)
        if not any(
            (m := _AIRFORCE_EXT_ID_RE.match(r.get("external_id") or ""))
            and m.group(3) == want_pr
            for r in bot_runs
        ):
            return "missing"
    top_id = max(bot_runs, key=lambda r: r.get("id") or 0)
    completed = [r for r in bot_runs if r.get("status") == "completed"]
    if not completed:
        return "blocked"
    top_done = max(
        completed,
        key=lambda r: (r.get("completed_at") or "", r.get("id") or 0),
    )
    if (
        top_id.get("status") == "completed"
        and top_id.get("conclusion") == "success"
        and top_done.get("conclusion") == "success"
    ):
        return "passed"
    return "blocked"


DEFAULT_ISSUE_TITLE = "dev blocked from promoting to test"
LEGACY_ISSUE_TITLE = "dev kommt nicht nach test"


def find_gate_issue(issues: list[dict], issue_title: str) -> tuple[int | None, bool]:
    """Locate the open blocker issue, migrating an existing legacy title if present."""
    for item in issues:
        if "pull_request" not in item and item.get("title") == issue_title:
            return item["number"], False
    if issue_title != LEGACY_ISSUE_TITLE:
        for item in issues:
            if "pull_request" not in item and item.get("title") == LEGACY_ISSUE_TITLE:
                return item["number"], True
    return None, False


def main() -> None:
    repo = os.environ["REPO"]
    issue_title = os.environ.get("ISSUE_TITLE") or DEFAULT_ISSUE_TITLE
    event = os.environ.get("EVENT") or ""
    wr_branch = os.environ.get("WR_BRANCH") or ""
    required_checks = [
        line.strip()
        for line in (os.environ.get("REQUIRED_CHECKS") or "").splitlines()
        if line.strip()
    ]
    review_required = (os.environ.get("REVIEW_REQUIRED") or "yes").lower() == "yes"
    allow_out_of_scope = (os.environ.get("ALLOW_OUT_OF_SCOPE") or "false").lower() == "true"

    def report(reason: str, lines: list[str]) -> None:
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
            handle.write("## %s\n\n%s\n\n%s\n" % (issue_title, reason, "\n".join(lines)))
        print(reason)
        for line in lines:
            print("  " + line)
        body = ["**%s**" % reason, ""] + lines + [
            "",
            "_This issue closes itself as soon as `test` has been fast-forwarded._",
            "_It is not a defect of this workflow, but the state of `dev`._",
        ]
        old = gh_json("repos/%s/issues?state=open&per_page=100" % repo) or []
        number, legacy = find_gate_issue(old, issue_title)
        if number:
            cmd = ["gh", "issue", "edit", str(number), "-R", repo, "--body", "\n".join(body)]
            if legacy:
                cmd += ["--title", issue_title]
            subprocess.run(cmd, capture_output=True, text=True)
        else:
            subprocess.run(
                [
                    "gh", "issue", "create", "-R", repo,
                    "--title", issue_title, "--body", "\n".join(body),
                ],
                capture_output=True,
                text=True,
            )

    def close_issue(text: str) -> None:
        old = gh_json("repos/%s/issues?state=open&per_page=100" % repo) or []
        number, _legacy = find_gate_issue(old, issue_title)
        if number:
            subprocess.run(
                ["gh", "issue", "close", str(number), "-R", repo, "--comment", text],
                capture_output=True,
                text=True,
            )

    def paginated_gh(path: str):
        pages = gh_json(path, "--paginate", "--slurp", loud=True)
        if pages is None:
            report(
                "Review data could not be read.",
                [
                    "GitHub did not return all pages for `%s`." % path,
                    "No commit is promoted while a review source is unavailable.",
                ],
            )
            raise SystemExit(0)
        if not isinstance(pages, list):
            report(
                "Review data had an unexpected shape.",
                [
                    "GitHub returned a non-list response for `%s`." % path,
                    "No commit is promoted until the response is readable.",
                ],
            )
            raise SystemExit(0)
        if pages and isinstance(pages[0], list):
            if any(not isinstance(page, list) for page in pages):
                report(
                    "Review data had an unexpected shape.",
                    [
                        "GitHub mixed page shapes for `%s`." % path,
                        "No commit is promoted until the response is readable.",
                    ],
                )
                raise SystemExit(0)
            return [item for page in pages for item in page]
        return pages

    if event == "workflow_run" and wr_branch != "dev":
        print("workflow_run came from '%s', not dev - nothing to do." % wr_branch)
        sys.exit(0)

    subprocess.run(["git", "fetch", "origin", "--prune"], capture_output=True)
    dev = git("rev-parse", "origin/dev")
    main_sha = git("rev-parse", "origin/main")
    test = git("rev-parse", "--verify", "-q", "origin/test", check=False)

    if not dev or not main_sha:
        print("::error::dev or main cannot be resolved.")
        sys.exit(1)

    empty = (
        test is not None
        and test != main_sha
        and git("diff", "--quiet", main_sha, test, check=False) is not None
    )

    def contains_main(sha: str) -> bool:
        base = git("merge-base", main_sha, sha, check=False)
        return bool(base) and (
            base == main_sha or git("diff", "--quiet", base, main_sha, check=False) is not None
        )

    candidate = test is not None and test != main_sha and not empty and contains_main(test)
    stale = test is not None and test != main_sha and not candidate and not empty
    if empty:
        print("test is ahead of main but carries NO change (empty diff) - fast-forwarding.")
    if stale:
        print("test sits BEHIND main - `main` is the basis, `test` is pulled along.")
    basis = test if (test is not None and not stale) else main_sha
    creating = test is None

    if dev == basis:
        close_issue("`test` is on the state of `dev` - nothing open.")
        print("test == dev, nothing to do.")
        sys.exit(0)

    if git("merge-base", "--is-ancestor", basis, dev, check=False) is None:
        report(
            "`dev` cannot fast-forward `test` - the branches have drifted apart.",
            [
                "That must not happen in this chain: `main` -> `test` -> `dev` are",
                "pure fast-forwards. Repair by merging the foreign state into `dev`.",
                "**No cherry-pick.**",
            ],
        )
        sys.exit(0)

    if candidate and event != "workflow_dispatch":
        ahead = git("rev-list", "--count", "%s..%s" % (main_sha, test)) or "?"
        report(
            "`test` carries a candidate that has not been delivered yet.",
            [
                "`test` is %s commit(s) ahead of `main`. Deliver it via" % ahead,
                "`promote-to-main` / `release to main`, or dispatch this workflow",
                "manually to replace the candidate with the newest `dev` state.",
            ],
        )
        sys.exit(0)

    # ---- Point 1: required checks -------------------------------------------
    check_data = gh_json("repos/%s/commits/%s/check-runs?per_page=100" % (repo, dev), loud=True)
    if check_data is None:
        report(
            "The gate could NOT READ the checks.",
            [
                "The check-run query failed - see the `::error::` line in the run log.",
                "Nothing goes through the gate while checks are unreadable.",
            ],
        )
        sys.exit(1)

    latest = {}
    for run in check_data.get("check_runs", []):
        name = run.get("name") or ""
        prior = latest.get(name)
        if prior is None or (run.get("started_at") or "") > (prior.get("started_at") or ""):
            latest[name] = run

    missing = [name for name in required_checks if name not in latest]
    if missing:
        report(
            "A required check NEVER STARTED on the `dev` head.",
            [
                "No run at all: " + ", ".join("`%s`" % name for name in missing),
                "",
                "Most likely cause: the commit was pushed with `GITHUB_TOKEN`, which",
                "triggers no workflows. Dispatch the check manually or merge a PR into `dev`.",
                "",
                "Head: `%s`" % dev[:8],
            ],
        )
        sys.exit(0)

    pending = [
        name for name in required_checks if name in latest and latest[name].get("status") != "completed"
    ]
    if pending:
        report(
            "The checks on the `dev` head are still running.",
            [
                "Not finished yet: " + ", ".join("`%s`" % name for name in pending),
                "",
                "Freeing the runner immediately; `workflow_run` re-triggers on completion.",
                "",
                "State: `%s`" % dev[:8],
            ],
        )
        sys.exit(0)

    red = [
        name
        for name in required_checks
        if latest.get(name, {}).get("conclusion") not in ("success", "skipped", "neutral")
    ]
    if red:
        lines = ["Red on `%s`:" % dev[:8], ""]
        for name in red:
            item = latest.get(name, {})
            lines.append(
                "- `%s` -> **%s**  %s"
                % (name, item.get("conclusion") or "missing", item.get("html_url") or "")
            )
        report("`dev` is red.", lines)
        sys.exit(0)

    # ---- Point 2+3: reviews and open legacy high findings -------------------
    without: list[tuple[str, str]] = []
    high: list[tuple[str, str, list[int], str]] = []
    high_keys: set[tuple[str, str]] = set()

    def source_zero_sync(sha: str, parents: list[str], pulls: list[dict]) -> bool:
        if (
            len(parents) != 2
            or len(set(parents)) != 2
            or not all(re.fullmatch(r"[0-9a-f]{40}", v) for v in [sha, *parents])
        ):
            return False
        tree = git("rev-parse", sha + "^{tree}") or ""
        if not re.fullmatch(r"[0-9a-f]{40}", tree) or git("rev-parse", parents[1] + "^{tree}") != tree:
            return False
        for cand in pulls:
            number = cand.get("number")
            if type(number) is not int or number <= 0:
                continue
            full = gh_json("repos/%s/pulls/%s" % (repo, number), loud=True)
            if not isinstance(full, dict):
                continue
            head, base = full.get("head"), full.get("base")
            if not isinstance(head, dict) or not isinstance(base, dict):
                continue
            head_repo, base_repo = head.get("repo"), base.get("repo")
            if not isinstance(head_repo, dict) or not isinstance(base_repo, dict):
                continue
            outer = full.get("merge_commit_sha") or ""
            if (
                type(full.get("number")) is not int
                or full["number"] != number
                or full.get("state") != "closed"
                or full.get("merged") is not True
                or not isinstance(full.get("merged_at"), str)
                or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z", full["merged_at"])
                or head.get("sha") != sha
                or base.get("ref") != "dev"
                or head_repo.get("full_name") != repo
                or base_repo.get("full_name") != repo
                or head_repo.get("fork") is not False
                or not isinstance(outer, str)
                or not re.fullmatch(r"[0-9a-f]{40}", outer)
            ):
                continue
            recorded = git("rev-list", "--parents", "-1", outer)
            if (
                recorded is not None
                and recorded.split() == [outer, parents[1], sha]
                and git("rev-parse", outer + "^{tree}") == tree
                and git("merge-base", "--is-ancestor", outer, dev) == ""
            ):
                return True
        return False

    if not review_required:
        print("The review is not required in this repo.")
    else:
        raw = git("log", "%s..%s" % (basis, dev), "-z", "--format=%H" + SEP + "%an" + SEP + "%s") or ""
        entries = []
        malformed = []
        for record in raw.split("\x00"):
            if not record:
                continue
            parts = record.split(SEP)
            if len(parts) == 3 and re.fullmatch(r"[0-9a-f]{40}", parts[0]):
                entries.append(parts)
                continue
            sha_match = re.match(r"[0-9a-f]{40}", record)
            if not sha_match:
                report(
                    "The commit list could not be read.",
                    [
                        "A `git log` record had no leading SHA: `%s`."
                        % record[:80].replace("`", "'"),
                    ],
                )
                raise SystemExit(0)
            malformed.append((sha_match.group(0), "(unparseable log record)"))
        candidate_shas = {parts[0] for parts in entries} | {sha for sha, _ in malformed}
        without.extend(malformed)

        def commit_is_trusted_bot(sha: str) -> bool:
            pulls = paginated_gh("repos/%s/commits/%s/pulls?per_page=100" % (repo, sha))
            for pull in pulls:
                base_repo = ((pull.get("base") or {}).get("repo") or {}).get("full_name")
                user = pull.get("user") or {}
                nr = pull.get("number")
                if not (
                    pull.get("merged_at")
                    and nr
                    and base_repo == repo
                    and user.get("type") == "Bot"
                    and user.get("login") in TRUSTED_BOTS
                ):
                    continue
                commits = paginated_gh("repos/%s/pulls/%s/commits?per_page=100" % (repo, nr))
                full = gh_json("repos/%s/pulls/%s" % (repo, nr))
                expected = (full or {}).get("commits")
                if not commits or not isinstance(expected, int) or expected != len(commits):
                    continue
                if sha not in {c.get("sha") for c in commits}:
                    continue
                if all(
                    (c.get("author") or {}).get("type") == "Bot"
                    and (c.get("author") or {}).get("login") == user.get("login")
                    and (((c.get("commit") or {}).get("committer") or {}).get("email") == "noreply@github.com")
                    and (((c.get("commit") or {}).get("verification") or {}).get("verified") is True)
                    for c in commits
                ):
                    return True
            return False

        airforce_check_cache: dict[str, list[dict] | None] = {}
        airforce_pr_commits_cache: dict[int, set[str]] = {}

        def _airforce_gh_list(path: str):
            pages = gh_json(path, "--paginate", "--slurp")
            if pages is None:
                return None
            if pages and isinstance(pages[0], list):
                return [item for page in pages for item in page]
            return pages if isinstance(pages, list) else []

        def _airforce_check_runs(check_sha: str):
            if not check_sha:
                return []
            if check_sha in airforce_check_cache:
                return airforce_check_cache[check_sha]
            pages = gh_json(
                "repos/%s/commits/%s/check-runs?check_name=airforce-review&per_page=100"
                % (repo, check_sha),
                "--paginate",
                "--slurp",
            )
            if pages is None:
                airforce_check_cache[check_sha] = None
                return None
            runs = []
            for page in (pages if isinstance(pages, list) else [pages]):
                if isinstance(page, dict):
                    runs.extend(page.get("check_runs") or [])
            bot_runs = [
                r
                for r in runs
                if ((r.get("app") or {}).get("slug") == "airforce-review-bot"
                    and r.get("name") == "airforce-review")
            ]
            airforce_check_cache[check_sha] = bot_runs
            return bot_runs

        def commit_airforce_review_state(sha: str) -> str:
            if airforce_standing_verdict(_airforce_check_runs(sha)) == "blocked":
                return "blocked"
            pulls = _airforce_gh_list("repos/%s/commits/%s/pulls?per_page=100" % (repo, sha))
            if pulls is None:
                return "blocked"
            saw_passed = False
            for pull in pulls:
                base_repo = ((pull.get("base") or {}).get("repo") or {}).get("full_name")
                base_ref = (pull.get("base") or {}).get("ref") or ""
                nr = pull.get("number")
                head_sha = (pull.get("head") or {}).get("sha") or ""
                if not (
                    pull.get("merged_at")
                    and nr
                    and base_repo == repo
                    and base_ref in ("dev", "test", "main")
                    and head_sha
                ):
                    continue
                if sha != head_sha:
                    if nr not in airforce_pr_commits_cache:
                        pr_commits = _airforce_gh_list("repos/%s/pulls/%s/commits?per_page=100" % (repo, nr))
                        if pr_commits is None:
                            return "blocked"
                        airforce_pr_commits_cache[nr] = {c.get("sha") for c in pr_commits}
                    if sha not in airforce_pr_commits_cache[nr]:
                        continue
                verdict = airforce_standing_verdict(_airforce_check_runs(head_sha), pr_num=nr)
                if verdict == "blocked":
                    return "blocked"
                if verdict == "passed":
                    saw_passed = True
            return "passed" if saw_passed else "missing"

        for sha, _author, subject in entries:
            if commit_is_trusted_bot(sha):
                continue
            parents = (git("rev-list", "--parents", "-1", sha) or "").split()[1:]
            pulls: list[dict] = []
            if len(parents) > 1:
                pulls = paginated_gh("repos/%s/commits/%s/pulls?per_page=100" % (repo, sha))
                if any(p.get("merged_at") and p.get("merge_commit_sha") == sha for p in pulls):
                    continue
            files = (git("show", "--name-only", "--format=", "--first-parent", "-m", sha) or "").splitlines()
            if not any(path.endswith(CODE) for path in files):
                continue
            af_state = commit_airforce_review_state(sha)
            if af_state == "blocked":
                without.append((sha, subject))
                continue

            commit_comments = paginated_gh("repos/%s/commits/%s/comments?per_page=100" % (repo, sha))
            review_seen = any(
                (c.get("user") or {}).get("type") == "Bot"
                and (c.get("user") or {}).get("login") == REVIEW_BOT
                for c in commit_comments
            )
            exact_found = [c for c in commit_comments if is_complete_bot_comment(c, sha)]
            exact_incomplete = [c for c in commit_comments if is_incomplete_bot_entry(c, sha)]
            fallback_found: list[dict] = []
            fallback_incomplete: list[dict] = []
            pr_comments: list[dict] = []

            commit_pulls = paginated_gh("repos/%s/commits/%s/pulls?per_page=100" % (repo, sha))
            for pull in commit_pulls:
                nr = pull.get("number")
                if not nr:
                    continue
                review_head = normal_merge_review_head(pull, sha, candidate_shas)
                for review in paginated_gh("repos/%s/pulls/%s/reviews?per_page=100" % (repo, nr)):
                    review_seen |= (
                        (review.get("user") or {}).get("type") == "Bot"
                        and (review.get("user") or {}).get("login") == REVIEW_BOT
                    )
                    if str(review.get("state") or "").upper() not in SUBMITTED_REVIEW_STATES:
                        continue
                    if review.get("commit_id") == sha:
                        if is_complete_bot_review(review, sha):
                            exact_found.append(
                                {
                                    "id": review.get("id") or 0,
                                    "body": review.get("body") or "",
                                    "created_at": review.get("submitted_at") or "",
                                    "html_url": review.get("html_url") or "",
                                }
                            )
                        elif is_incomplete_bot_entry(review, sha):
                            exact_incomplete.append(
                                {
                                    "id": review.get("id") or 0,
                                    "body": review.get("body") or "",
                                    "created_at": review.get("submitted_at") or "",
                                }
                            )
                    if review_head and review_head != sha and review.get("commit_id") == review_head:
                        if is_complete_bot_review(review, review_head):
                            fallback_found.append(
                                {
                                    "id": review.get("id") or 0,
                                    "body": review.get("body") or "",
                                    "created_at": review.get("submitted_at") or "",
                                    "html_url": review.get("html_url") or "",
                                    "review_head": review_head,
                                }
                            )
                        elif is_incomplete_bot_entry(review, review_head):
                            fallback_incomplete.append(
                                {
                                    "id": review.get("id") or 0,
                                    "body": review.get("body") or "",
                                    "created_at": review.get("submitted_at") or "",
                                    "review_head": review_head,
                                }
                            )
                pr_comments += paginated_gh("repos/%s/issues/%s/comments?per_page=100" % (repo, nr))

            # Separate coverage from findings: an incomplete legacy rerun can
            # invalidate legacy coverage without hiding unresolved high findings
            # from the last completed legacy verdict in either evidence group.
            legacy_covered = evaluate_legacy_coverage(
                exact_found, exact_incomplete, fallback_found, fallback_incomplete
            )
            if not legacy_covered and af_state != "passed":
                if not (len(parents) == 2 and not review_seen and source_zero_sync(sha, parents, pulls)):
                    without.append((sha, subject))

            finding_evidence = latest_finding_evidence(exact_found, fallback_found)
            if not finding_evidence:
                continue

            if any(high_finding_count(c.get("body") or "") for c in finding_evidence):
                head_comments: dict[str, list[dict]] = {}
                for review_head in response_comment_heads(finding_evidence, sha):
                    head_comments[review_head] = paginated_gh(
                        "repos/%s/commits/%s/comments?per_page=100" % (repo, review_head)
                    )

                rights: dict[str, str] = {}
                marker_re = (
                    r"#erledigt|#fehlalarm|#outofscope"
                    if allow_out_of_scope
                    else r"#erledigt|#fehlalarm"
                )

                def _write_right(login: str | None) -> bool:
                    if not login:
                        return False
                    if login not in rights:
                        data = gh_json("repos/%s/collaborators/%s/permission" % (repo, login))
                        if data is None:
                            print("::warning::cannot verify write access for %s - answer not counted" % login)
                        rights[login] = (data or {}).get("permission") or ""
                    return rights[login] in ("admin", "write")

                def _is_answer(comment: dict, review: dict) -> bool:
                    if (comment.get("created_at") or "") <= (review.get("created_at") or ""):
                        return False
                    if not re.search(marker_re, comment.get("body") or "", re.I):
                        return False
                    return _write_right((comment.get("user") or {}).get("login"))

                def _accepted(review: dict) -> list[dict]:
                    answer_comments = response_comments_for_evidence(
                        review, sha, commit_comments, pr_comments, head_comments
                    )
                    return [c for c in answer_comments if _is_answer(c, review)]

                scoped: dict[int, dict[int, set[int]]] = {}

                def _deferred(review: dict) -> dict[int, set[int]]:
                    if id(review) not in scoped:
                        scoped[id(review)] = verified_out_of_scope(
                            _accepted(review),
                            lambda ticket: gh_json("repos/%s/issues/%d" % (repo, ticket), loud=True),
                        )
                    return scoped[id(review)]

                for review, still_open, deferred in reviews_with_open_high(
                    finding_evidence,
                    lambda r: [answered_numbers(c.get("body") or "") for c in _accepted(r)],
                    _deferred,
                    allow_out_of_scope=allow_out_of_scope,
                ):
                    if allow_out_of_scope and deferred:
                        print(
                            "Review deferrals: "
                            + json.dumps(
                                {
                                    "commit": review_response_sha(review, sha),
                                    "out_of_scope_high": len(deferred),
                                    "tickets": {str(n): sorted(_deferred(review)[n]) for n in deferred},
                                }
                            )
                        )
                    if still_open:
                        response_sha = review_response_sha(review, sha)
                        review_url = review.get("html_url") or ""
                        high_key = (response_sha, review_url)
                        if high_key not in high_keys:
                            high_keys.add(high_key)
                            high.append((response_sha, subject, still_open, review_url))

    if without or high:
        lines = []
        if high:
            lines += ["**Open high-severity findings** - fix first, then promotion resumes:", ""]
            for sha, subject, numbers, url in high:
                lines.append(
                    "- `%s` open finding(s) %s - %s  %s"
                    % (sha[:8], ", ".join("#%d" % n for n in numbers), subject, url)
                )
            lines += [
                "",
                "Closing: attach a comment to THIS commit containing",
                "`#erledigt` (fixed) or `#fehlalarm` (with a reason).",
                "",
            ]
        if without:
            lines += ["**Without an automated review:**", ""]
            for sha, subject in without:
                lines.append("- `%s` %s" % (sha[:8], subject))
            lines += [
                "",
                "Catching up: comment `@airforce-review-bot /review` on the PR.",
                "",
            ]
        report("`dev` is green, but the review is not complete.", lines)
        sys.exit(0)

    # ---- fast-forward -------------------------------------------------------
    push = subprocess.run(
        ["git", "push", "origin", "%s:refs/heads/test" % dev],
        capture_output=True,
        text=True,
    )
    if push.returncode != 0:
        print("::error::Fast-forwarding `test` failed: %s" % push.stderr.strip()[:400])
        sys.exit(1)

    count = git("rev-list", "--count", "%s..%s" % (basis, dev)) or "?"
    text = (
        "`test` %s onto `%s` (%s commit(s) from `dev`). All required checks green%s."
        % (
            "created" if creating else "fast-forwarded",
            dev[:8],
            count,
            ", every review present, no open high findings"
            if review_required
            else "; the review is NOT checked in this repo",
        )
    )
    print(text)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
        handle.write("## test fast-forwarded\n\n%s\n" % text)
    close_issue(text)


if __name__ == "__main__":
    main()
