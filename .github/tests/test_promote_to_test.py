"""Regression tests for promote_to_test.py and workflow trust boundaries."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / ".github" / "scripts" / "promote_to_test.py"
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"


def _load_gate_module():
    spec = importlib.util.spec_from_file_location("promote_to_test", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GATE = _load_gate_module()

SHA_A = "a" * 40
SHA_B = "b" * 40


def _review_body(sha: str, highs: int = 0, incomplete: bool = False) -> str:
    rows = "\n".join(
        f"| {idx} | src/a.py | issue {idx} | high |" for idx in range(1, highs + 1)
    )
    marker = (
        f"<!-- airforce-incomplete-review {sha} -->"
        if incomplete
        else f"<!-- airforce-review {sha} -->"
    )
    return (
        f"{marker}\n"
        f"<!-- airforce-schwere hoch={highs} mittel=0 -->\n"
        f"{rows}\n"
    )


class PromoteToTestReviewSemanticsTests(unittest.TestCase):
    def test_unnumbered_acknowledgment_clears_multi_finding_legacy_review(self) -> None:
        required = {1, 2, 3}
        answers = [GATE.answered_numbers("#erledigt fixed all items")]
        self.assertEqual(GATE.open_high_findings(required, answers), set())

        # Prose reasons starting with a number (HTTP status, year, issue ref) must
        # remain bare review-level acknowledgments rather than finding IDs.
        numeric_reason = [GATE.answered_numbers("#fehlalarm 404 is expected here")]
        self.assertEqual(GATE.open_high_findings({1}, numeric_reason), set())
        self.assertEqual(GATE.open_high_findings(required, numeric_reason), set())

        issue_ref_reason = [GATE.answered_numbers("#fehlalarm #42 tracks this separately")]
        self.assertEqual(GATE.open_high_findings({1}, issue_ref_reason), set())

        # Explicit opt-in per-finding acknowledgments close only the named findings
        # for both whitespace and comma separators after the marker.
        partial = [GATE.answered_numbers("#erledigt finding #1")]
        self.assertEqual(GATE.open_high_findings(required, partial), {2, 3})

        comma_partial = [GATE.answered_numbers("#erledigt, finding #1")]
        self.assertEqual(GATE.open_high_findings(required, comma_partial), {2, 3})

        comma_bare = [GATE.answered_numbers("#erledigt, fixed everything")]
        self.assertEqual(GATE.open_high_findings(required, comma_bare), set())

        with_colon = [GATE.answered_numbers("#erledigt finding #1: fixed")]
        self.assertEqual(GATE.open_high_findings(required, with_colon), {2, 3})

        both_numbered = [
            GATE.answered_numbers("#erledigt finding #1"),
            GATE.answered_numbers("#fehlalarm finding #2, finding #3 false positive"),
        ]
        self.assertEqual(GATE.open_high_findings(required, both_numbered), set())

        # Malformed finding IDs after `finding #` (with whitespace or comma separator)
        # must be rejected rather than falling back to a bare review-wide acknowledgment.
        for bad in (
            "#erledigt finding #0",
            "#erledigt, finding #0",
            "#erledigt finding #01",
            "#erledigt finding #-1",
            "#erledigt finding #abc",
            "#erledigt, finding #abc",
            "#erledigt finding #",
            "#erledigt, finding #",
            "#erledigt finding #1, #0",
            "#erledigt, finding #1, #0",
            "#erledigt finding #1, 2",
        ):
            with self.subTest(bad=bad):
                self.assertEqual(GATE.answered_numbers(bad), (set(), False))
                self.assertEqual(
                    GATE.open_high_findings(required, [GATE.answered_numbers(bad)]),
                    required,
                )

    def test_out_of_scope_disabled_by_default_and_requires_open_issue(self) -> None:
        review = {
            "id": 10,
            "created_at": "2026-12-01T10:00:00Z",
            "body": _review_body(SHA_A, highs=1),
            "html_url": "https://example.invalid/review/10",
        }
        comments = [
            {"body": "#outofscope 1 -> #42: tracked in follow-up issue"},
        ]

        # Closed issue must not be accepted even when deferrals are enabled.
        closed_lookup = lambda nr: {"number": nr, "state": "closed"}
        self.assertEqual(GATE.verified_out_of_scope(comments, closed_lookup), {})

        # Pull request with matching number must not be accepted.
        pr_lookup = lambda nr: {"number": nr, "state": "open", "pull_request": {}}
        self.assertEqual(GATE.verified_out_of_scope(comments, pr_lookup), {})

        # Open issue is accepted only when allow_out_of_scope=True.
        open_lookup = lambda nr: {"number": nr, "state": "open"}
        deferred = GATE.verified_out_of_scope(comments, open_lookup)
        self.assertEqual(deferred, {1: {42}})

        default_res = GATE.reviews_with_open_high(
            [review],
            lambda _r: [],
            lambda _r: deferred,
        )
        self.assertEqual(default_res, [(review, [1], [])])

        enabled_res = GATE.reviews_with_open_high(
            [review],
            lambda _r: [],
            lambda _r: deferred,
            allow_out_of_scope=True,
        )
        self.assertEqual(enabled_res, [(review, [], [1])])

    def test_newer_clean_rerun_supersedes_older_high_verdict(self) -> None:
        older_high = {
            "id": 1,
            "created_at": "2026-12-01T10:00:00Z",
            "body": _review_body(SHA_A, highs=2),
            "html_url": "https://example.invalid/review/1",
        }
        newer_clean = {
            "id": 2,
            "created_at": "2026-12-01T11:00:00Z",
            "body": _review_body(SHA_A, highs=0),
            "html_url": "https://example.invalid/review/2",
        }
        selected = GATE.latest_finding_evidence([older_high, newer_clean], [])
        self.assertEqual(selected, [newer_clean])
        open_highs = GATE.reviews_with_open_high(selected, lambda _r: [], lambda _r: {})
        self.assertEqual(open_highs, [])

    def test_incomplete_rerun_invalidates_coverage_without_clearing_prior_highs(self) -> None:
        earlier_high = {
            "id": 1,
            "created_at": "2026-12-01T10:00:00Z",
            "body": _review_body(SHA_A, highs=1),
            "html_url": "https://example.invalid/review/1",
        }
        newer_incomplete = {
            "id": 2,
            "created_at": "2026-12-01T12:00:00Z",
            "body": _review_body(SHA_A, highs=0, incomplete=True),
        }

        # Coverage is invalidated by the newer incomplete attempt.
        self.assertFalse(
            GATE.evaluate_legacy_coverage([earlier_high], [newer_incomplete], [], [])
        )
        # Findings from the last completed verdict remain binding even if Airforce review passed.
        selected = GATE.latest_finding_evidence([earlier_high], [])
        self.assertEqual(selected, [earlier_high])
        open_highs = GATE.reviews_with_open_high(selected, lambda _r: [], lambda _r: {})
        self.assertEqual(open_highs, [(earlier_high, [1], [])])

    def test_exact_and_fallback_evidence_stay_independent(self) -> None:
        exact_clean = {
            "id": 1,
            "created_at": "2026-12-01T10:00:00Z",
            "body": _review_body(SHA_A, highs=0),
            "html_url": "https://example.invalid/exact/1",
        }
        fallback_high = {
            "id": 2,
            "created_at": "2026-12-01T11:00:00Z",
            "body": _review_body(SHA_B, highs=1),
            "html_url": "https://example.invalid/fallback/2",
            "review_head": SHA_B,
        }
        selected = GATE.latest_finding_evidence([exact_clean], [fallback_high])
        self.assertEqual(len(selected), 2)
        open_highs = GATE.reviews_with_open_high(selected, lambda _r: [], lambda _r: {})
        self.assertEqual(open_highs, [(fallback_high, [1], [])])

        # Exact commit comments cannot answer fallback PR-head findings and vice versa.
        commit_comments = [{"id": 100, "body": "#erledigt"}]
        pr_comments = [{"id": 200, "body": "discussion"}]
        head_comments = {SHA_B: [{"id": 300, "body": "#fehlalarm reason"}]}
        self.assertEqual(
            GATE.response_comments_for_evidence(
                fallback_high, SHA_A, commit_comments, pr_comments, head_comments
            ),
            pr_comments + head_comments[SHA_B],
        )
        self.assertEqual(
            GATE.response_comments_for_evidence(
                exact_clean, SHA_A, commit_comments, pr_comments, head_comments
            ),
            pr_comments + commit_comments,
        )

    def test_normal_merge_review_head_validates_git_graph(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            def run_git(*args: str, check: bool = True):
                res = subprocess.run(
                    ["git", "-C", tmp, *args],
                    capture_output=True,
                    text=True,
                )
                if res.returncode != 0:
                    if check:
                        raise AssertionError(res.stderr)
                    return None
                return res.stdout.strip()

            run_git("init", "-b", "dev")
            run_git("config", "user.name", "Test")
            run_git("config", "user.email", "test@example.invalid")
            run_git("config", "commit.gpgsign", "false")

            (Path(tmp) / "base.txt").write_text("base\n", encoding="utf-8")
            run_git("add", "base.txt")
            run_git("commit", "-m", "base")

            run_git("checkout", "-b", "feature")
            (Path(tmp) / "a.py").write_text("x = 1\n", encoding="utf-8")
            run_git("add", "a.py")
            run_git("commit", "-m", "first pr commit")
            commit1 = run_git("rev-parse", "HEAD")

            (Path(tmp) / "b.py").write_text("y = 2\n", encoding="utf-8")
            run_git("add", "b.py")
            run_git("commit", "-m", "second pr commit")
            pr_head = run_git("rev-parse", "HEAD")

            run_git("checkout", "dev")
            run_git("merge", "--no-ff", "feature", "-m", "Merge PR #1")
            merge_sha = run_git("rev-parse", "HEAD")

            pull = {
                "merged_at": "2026-12-01T12:00:00Z",
                "base": {"ref": "dev"},
                "head": {"sha": pr_head},
                "merge_commit_sha": merge_sha,
            }
            candidates = {commit1, pr_head, merge_sha}

            # Earlier commit introduced by normal merge gets final PR-head fallback.
            self.assertEqual(
                GATE.normal_merge_review_head(pull, commit1, candidates, run_git=run_git),
                pr_head,
            )
            # Commit outside candidate set or wrong base branch is rejected.
            self.assertIsNone(
                GATE.normal_merge_review_head(pull, commit1, {commit1, pr_head}, run_git=run_git)
            )
            wrong_base = dict(pull, base={"ref": "main"})
            self.assertIsNone(
                GATE.normal_merge_review_head(wrong_base, commit1, candidates, run_git=run_git)
            )


class WorkflowTrustBoundaryTests(unittest.TestCase):
    def test_promote_to_test_checks_out_workflow_revision_not_dev(self) -> None:
        text = (WORKFLOWS_DIR / "promote-to-test.yml").read_text(encoding="utf-8")
        self.assertIn("ref: ${{ github.sha }}", text)
        self.assertIsNone(re.search(r"^\s+ref:\s*dev\s*$", text, re.M))

    def test_sync_main_to_dev_loads_driver_from_trusted_sha(self) -> None:
        text = (WORKFLOWS_DIR / "sync-main-to-dev.yml").read_text(encoding="utf-8")
        self.assertIn('git show "${TRUSTED_SHA}:.github/scripts/sync_main_to_dev.sh"', text)
        self.assertNotIn("bash .github/scripts/sync_main_to_dev.sh", text)

    def test_secret_scan_runs_from_trusted_base_via_pull_request_target(self) -> None:
        text = (WORKFLOWS_DIR / "secret-scan.yml").read_text(encoding="utf-8")
        self.assertIn("pull_request_target:", text)
        self.assertIn("workflow_dispatch:", text)
        self.assertIsNone(re.search(r"^\s+pull_request:\s*$", text, re.M))
        self.assertIn("ref: ${{ github.sha }}", text)
        self.assertIn('TRUSTED_CFG="${RUNNER_TEMP:?}/gitleaks.toml"', text)
        self.assertIn('git fetch --no-tags origin "refs/pull/${PR_NUMBER}/head"', text)
        self.assertNotIn("secret_scan.sh", text)
        self.assertFalse((REPO_ROOT / ".github" / "scripts" / "secret_scan.sh").exists())

        promote_main = (REPO_ROOT / ".github" / "scripts" / "promote_to_main.sh").read_text(encoding="utf-8")
        self.assertIn("origin/main:.github/workflows/secret-scan.yml", promote_main)
        self.assertIn("Mandatory first-release secret scan", promote_main)


if __name__ == "__main__":
    unittest.main()
