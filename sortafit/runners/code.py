"""Sorta.Fit code runner -- implements cards in isolated git worktrees.

Port of runners/code.sh. The most complex runner: fetch origin -> for each card:
create branch slug -> setup_worktree -> render code.md -> run Claude in worktree ->
check for commits -> push branch -> check for existing PR (rework) or create new PR ->
transition -> cleanup worktree.
"""
from __future__ import annotations

import subprocess
import tempfile
import time
from pathlib import Path

from sortafit.claude import CLAUDE_NONPROGRESS, get_last_blocker, get_last_stderr
from sortafit.deps import has_label_blockers
from sortafit.events import log_event
from sortafit.failure_classifier import classify_failure
from sortafit.runners.base import BaseRunner, ClaudeRateLimited
from sortafit.runner_lib import (
    SetupCommandError,
    enforce_diff_limits,
    enforce_protected_paths,
    is_deterministically_blocked,
    missing_write_permissions,
    resolve_chain_base,
    resolve_repo_label_and_path,
    runner_transition,
    setup_worktree,
    write_permission_error_message,
)
from sortafit.utils import (
    extract_pr_url,
    find_gh,
    log_error,
    log_info,
    log_step,
    log_warn,
    slugify,
)


class CodeRunner(BaseRunner):
    name = "code"
    supports_parallel = True

    def __init__(self, config, adapter) -> None:
        super().__init__(config, adapter)
        self._gh = find_gh()
        # Per-card resolution: ``self._repo_root`` and ``self._repo_label``
        # are assigned in ``process_card`` after consulting
        # ``resolve_repo_label_and_path``. Default to ``config.target_repo``
        # so single-repo mode keeps working before the first card runs.
        self._repo_root = config.target_repo
        self._repo_label = ""
        # Worktrees are created under the resolved target repo (assigned
        # per-card in ``process_card``) so Claude and its tooling run from the
        # target, not sorta.fit. ``_worktree_base`` keeps a single-repo default
        # for callers / tests that read it before the first card resolves.
        self._worktree_base = str(Path(config.target_repo) / ".worktrees")
        self._worktree_dir = self._worktree_base

    def run(self) -> int:
        """Override to clean up the worktree dir after the main loop.

        The pre-loop ``git fetch`` was removed — multi-repo routing means
        we don't yet know which repo to fetch until each card resolves.
        ``process_card`` does a per-card fetch against the resolved repo.
        """
        cards = super().run()

        # Clean up empty ``.worktrees`` bases. Worktrees now live under each
        # target repo, so sweep every repo this runner may have touched and
        # remove empty per-card shells (and the base itself when empty) so the
        # operator never sees stale directories inside their project.
        for root in self._candidate_repo_roots():
            try:
                base = Path(root) / ".worktrees"
                if not base.is_dir():
                    continue
                for child in base.iterdir():
                    if child.is_dir() and not any(child.iterdir()):
                        try:
                            child.rmdir()
                        except OSError:
                            pass
                if not any(base.iterdir()):
                    base.rmdir()
            except Exception:
                pass

        return cards

    def process_card(self, issue_key: str) -> str:
        try:
            title = self.adapter.get_card_title(issue_key)
        except Exception:
            log_warn(f"Failed to fetch title for {issue_key}. Skipping.")
            return "skipped"

        # Resolve the target repo for this card before any git operation.
        # The resolver swallows adapter exceptions internally (logs a
        # warning and falls back to ``config.target_repo``), so a label
        # fetch failure routes the card to the default repo instead of
        # crashing the runner.
        self._repo_label, self._repo_root = resolve_repo_label_and_path(
            issue_key, self.adapter, self.config,
        )

        # Deterministic-failure guard (failure modes 2-4). If a prior cycle
        # blocked this card for a reason that will repeat identically (missing
        # write permission, setup failure, non-progress) and no human has
        # replied with a ``---`` note since, skip instead of burning tokens
        # re-running the same failure. Reads the unfiltered thread so the bot
        # marker comment is visible.
        try:
            full_comments = self._get_card_comments(issue_key)
        except Exception:
            full_comments = ""
        if is_deterministically_blocked(full_comments):
            log_info(
                f"Skipping {issue_key}: previously blocked by a deterministic "
                f"failure; awaiting human input (reply with a `---` note to retry)."
            )
            return "skipped"

        # Write-permission precheck (failure mode 2). Headless ``claude -p`` has
        # no interactive approver, so a target repo that does not grant
        # Write/Edit produces a silent zero-commit run. Fail loudly and
        # deterministically with an actionable message instead.
        missing = missing_write_permissions(self._repo_root, self.config)
        if missing:
            log_error(
                f"Claude lacks {'/'.join(missing)} permission for "
                f"{self._repo_root}; failing {issue_key} loudly."
            )
            self._last_failure_category = "permissions"
            self._last_failure_detail = (
                f"Claude lacks {'/'.join(missing)} permission for "
                f"{self._repo_root} in headless mode."
            )
            self._fail_deterministic(
                issue_key,
                write_permission_error_message(self._repo_root, missing),
            )
            return "failed"

        # Two-layer dependency check:
        # 1. resolve_chain_base handles standard deps (blocks, parent) via branch chaining
        # 2. When chaining resolves, has_label_blockers catches label-based deps separately
        #    (_iter_blocking_deps intentionally skips labels; they need a dedicated check)
        # 3. When chaining doesn't apply, _check_dependencies catches all dep types
        chain_branch = resolve_chain_base(
            issue_key, self.adapter, self.config, self._repo_root,
            repo_label=self._repo_label,
        )

        if not chain_branch:
            if self._check_dependencies(issue_key):
                log_info(f"Skipping {issue_key}: blocked by unresolved dependencies.")
                return "skipped"
        else:
            if has_label_blockers(issue_key, self.adapter, self.config):
                log_info(f"Skipping {issue_key}: blocked by label-based dependencies despite chain availability.")
                return "skipped"

        effective_base = chain_branch or self.config.git_base_branch
        pr_base = chain_branch or self.config.git_base_branch
        base_ref = f"origin/{chain_branch}" if chain_branch else None

        try:
            description = self._get_card_description(issue_key)
        except Exception:
            log_warn(f"Failed to fetch description for {issue_key}. Skipping.")
            return "skipped"

        try:
            comments = self._get_card_comments(issue_key, for_prompt=True)
        except Exception:
            log_warn(f"Failed to fetch comments for {issue_key}. Skipping.")
            return "skipped"

        # Approval-gate fast path: if a previous cycle already posted the
        # ``code:pre-pr`` request and the operator has not yet decided,
        # bail out before spending Claude credits re-running the
        # implementation. Same for an already-rejected record. We only
        # short-circuit when a record exists; the first encounter still
        # falls through so Claude builds the diff that would be merged.
        if self._is_gate_configured("pre-pr") and not self.config.dry_run:
            from sortafit.approval_store import read_decision
            existing = read_decision(self.config.sorta_root, issue_key, "pre-pr")
            if existing is not None and existing.status in ("pending", "rejected"):
                gate = self._check_approval_gate(issue_key, "pre-pr")
                if gate == "pending":
                    log_info(
                        f"{issue_key}: pre-pr approval still pending; "
                        f"skipping Claude rerun this cycle."
                    )
                    return "skipped"
                if gate == "rejected":
                    log_info(
                        f"{issue_key}: pre-pr approval rejected; "
                        f"skipping Claude rerun."
                    )
                    return "failed"
                # gate == "approved" — fall through and run the
                # implementation as the operator has authorised the PR.

        log_step(f"Implementing: {issue_key} -- {title}")

        # Per-card fetch of origin/<base_branch> — runs after the dep
        # gates so cards that get skipped don't pay for a fetch, and
        # against the resolved repo so multi-repo cards refresh the
        # right remote before ``setup_worktree`` branches off.
        log_info(f"Fetching latest {self.config.git_base_branch}...")
        fetch_result = subprocess.run(
            ["git", "-C", self._repo_root, "fetch", "origin",
             self.config.git_base_branch],
            capture_output=True, text=True, encoding="utf-8",
        )
        if fetch_result.returncode != 0:
            log_warn(
                f"Could not fetch origin/{self.config.git_base_branch} "
                f"for {issue_key}."
            )
            return "failed"

        branch_slug = slugify(title)
        # Worktrees are created under the resolved target repo so Claude runs
        # from the target, not sorta.fit. ``_repo_root`` is already per-card, so
        # it uniquely scopes the path; the repo label stays in the branch name
        # (multi-repo) so two repos never collide on a shared remote branch.
        card_worktree_dir = str(Path(self._repo_root) / ".worktrees")
        if self._repo_label:
            branch_name = f"claude/{self._repo_label}/{issue_key}-{branch_slug}"
        else:
            branch_name = f"claude/{issue_key}-{branch_slug}"

        # Setup worktree
        try:
            card_worktree = setup_worktree(
                issue_key, branch_name, self._repo_root,
                card_worktree_dir, self.config,
                base_ref=base_ref,
            )
        except SetupCommandError as exc:
            # Dependency setup failed (SETUP_CMD or the default npm install).
            # Fail loudly and deterministically instead of proceeding with an
            # empty toolchain (which previously surfaced only as "No commits").
            log_error(f"Dependency setup failed for {issue_key}: {exc}")
            self._last_failure_category = "setup"
            self._last_failure_detail = str(exc)
            if self.config.dry_run:
                self._dry_run_log(issue_key, "add_comment",
                                  comment="dependency setup failed")
            else:
                self._fail_deterministic(
                    issue_key,
                    f"Sorta.Fit: dependency setup failed on "
                    f"{self._timestamp()}.\n\n{exc}",
                )
            return "failed"
        except Exception:
            card_worktree = None

        if not card_worktree:
            log_error(f"Worktree creation failed for {issue_key}")
            if self.config.dry_run:
                self._dry_run_log(issue_key, "add_comment",
                                  comment="worktree creation failed")
            else:
                self.adapter.add_comment(
                    issue_key,
                    f"Sorta.Fit: worktree creation failed on {self._timestamp()}.",
                )
            log_event("card_processed", self.config, runner_name=self.name,
                      card_key=issue_key, outcome="failed")
            return "failed"

        # Detect smart retry: if the bounce runner left a category marker,
        # use the per-category retry prompt instead of code.md.
        retry_category = None
        if self.config.smart_retry:
            from sortafit.retry import extract_retry_category
            retry_category = extract_retry_category(comments)

        if retry_category is not None:
            log_info(f"Smart retry for {issue_key}: category={retry_category.value}")
            review_feedback = self._extract_latest_review(comments)
            rc, implementation_result = self._render_and_run_claude_retry(
                retry_category,
                {
                    "CARD_KEY": issue_key,
                    "CARD_TITLE": title,
                    "CARD_DESCRIPTION": description,
                    "BRANCH_NAME": branch_name,
                    "BASE_BRANCH": effective_base,
                    "WORKTREE": card_worktree,
                    "REVIEW_FEEDBACK": review_feedback,
                },
                work_dir=card_worktree,
                card_key=issue_key,
            )
            log_event("smart_retry", self.config,
                      runner_name=self.name,
                      card_key=issue_key,
                      category=retry_category.value)
        else:
            # Run Claude in worktree (first attempt)
            rc, implementation_result = self._render_and_run_claude("code.md", {
                "CARD_KEY": issue_key,
                "CARD_TITLE": title,
                "CARD_DESCRIPTION": description,
                "CARD_COMMENTS": comments,
                "BRANCH_NAME": branch_name,
                "BASE_BRANCH": effective_base,
            }, work_dir=card_worktree, card_key=issue_key)

        if rc == 2:
            self._remove_worktree(card_worktree)
            raise ClaudeRateLimited()

        if rc == CLAUDE_NONPROGRESS:
            # The model stalled (repeated the same message with no writes) —
            # e.g. pinned by a target-repo Stop hook it cannot satisfy. Surface
            # its own stated blocker and mark deterministic so the card isn't
            # retried until a human intervenes.
            blocker = get_last_blocker().strip()
            log_error(f"Claude made no progress on {issue_key}; aborting.")
            self._last_failure_category = "nonprogress"
            self._last_failure_detail = (
                blocker or "repeated identical output with no file writes"
            )
            detail = (
                f"Sorta.Fit: Claude made no progress on {self._timestamp()} — it "
                f"repeated the same message with no file writes, which usually "
                f"means it is blocked and cannot proceed unattended."
            )
            if blocker:
                detail += f"\n\nClaude's last message:\n{blocker}"
            if self.config.dry_run:
                self._dry_run_log(issue_key, "add_comment",
                                  comment="no progress (deterministic)")
            else:
                self._fail_deterministic(issue_key, detail)
            self._remove_worktree(card_worktree)
            return "failed"

        if rc != 0:
            log_error(f"Claude failed for {issue_key}")
            stderr = get_last_stderr()
            category = classify_failure(claude_exit_code=rc, claude_stderr=stderr)
            self._last_failure_category = category.value
            self._last_failure_detail = (stderr or "").strip() or f"Claude exited {rc}"
            if self.config.dry_run:
                self._dry_run_log(issue_key, "add_comment",
                                  comment="implementation failed")
            else:
                self.adapter.add_comment(
                    issue_key,
                    f"Sorta.Fit: implementation failed on {self._timestamp()}. "
                    f"Manual intervention needed.",
                )
            self._remove_worktree(card_worktree)
            return "failed"

        # Check for commits
        try:
            result = subprocess.run(
                ["git", "-C", self._repo_root, "log",
                 f"origin/{effective_base}..{branch_name}", "--oneline"],
                capture_output=True, text=True, encoding="utf-8",
            )
            commit_count = len([l for l in result.stdout.strip().splitlines() if l.strip()])
        except Exception:
            commit_count = 0

        if commit_count == 0:
            log_warn(f"No commits on branch for {issue_key}.")
            if self.config.dry_run:
                self._dry_run_log(issue_key, "add_comment",
                                  comment="no commits produced")
            else:
                self.adapter.add_comment(
                    issue_key,
                    f"Sorta.Fit: no commits produced on {self._timestamp()}. Review needed.",
                )
            self._remove_worktree(card_worktree)
            return "failed"

        log_info(f"{commit_count} commit(s) on branch.")

        if self.config.dry_run:
            log_info(f"[DRY-RUN] Would push branch {branch_name} to origin")
            self._dry_run_log(issue_key, "push", branch=branch_name)

            # Read-only check: see if a PR already exists from a previous
            # non-dry-run cycle so the report can distinguish pr_create vs pr_update.
            existing_pr = ""
            try:
                result = subprocess.run(
                    [self._gh, "pr", "list", "--head", branch_name,
                     "--state", "open", "--json", "url", "--jq", ".[0].url"],
                    capture_output=True, text=True, encoding="utf-8", timeout=30,
                    cwd=self._repo_root,
                )
                existing_pr = result.stdout.strip()
                if existing_pr == "null":
                    existing_pr = ""
            except Exception:
                pass

            if existing_pr:
                log_info(f"[DRY-RUN] Would update existing PR {existing_pr}")
                self._dry_run_log(issue_key, "pr_update",
                                  pr_url=existing_pr, branch=branch_name)
            else:
                log_info(f"[DRY-RUN] Would create PR for {issue_key}")
                self._dry_run_log(issue_key, "pr_create",
                                  branch=branch_name, base=pr_base)
                try:
                    from sortafit.notifications import notify
                    notify(
                        self.config, "pr_opened",
                        card_key=issue_key, card_title=title,
                        runner_name=self.name, pr_url=existing_pr,
                    )
                except Exception:
                    pass
        else:
            # Check protected paths
            if enforce_protected_paths(
                self._repo_root, f"origin/{effective_base}", branch_name,
                self.config, self.adapter, issue_key, self.name,
            ):
                self._remove_worktree(card_worktree)
                return "failed"

            # Check diff size limits
            if enforce_diff_limits(
                self._repo_root, f"origin/{effective_base}", branch_name,
                self.config, self.adapter, issue_key, self.name,
            ):
                self._remove_worktree(card_worktree)
                return "failed"

            # Push branch to remote
            push_result = subprocess.run(
                ["git", "-C", card_worktree, "push", "-u", "origin", branch_name],
                capture_output=True, text=True, encoding="utf-8",
            )
            if push_result.returncode != 0:
                log_error(f"Failed to push branch {branch_name} for {issue_key}")
                self.adapter.add_comment(
                    issue_key,
                    f"Sorta.Fit: push failed on {self._timestamp()}. Branch: {branch_name}",
                )
                self._remove_worktree(card_worktree)
                return "failed"

            # Prepare PR body
            pr_body = (
                f"## {issue_key}: {title}\n\n"
                f"### Implementation Notes\n"
                f"{implementation_result}\n\n"
                f"### Test Plan\n"
                f"- [ ] All tests pass\n"
                f"- [ ] Build succeeds\n"
                f"- [ ] Acceptance criteria met\n"
                f"- [ ] Manual QA\n\n"
                f"---\n"
                f"Automated by Sorta.Fit"
            )

            # Approval gate (human-in-the-loop checkpoint). When configured
            # for ``code:pre-pr`` we pause here — the worktree is removed
            # and the card returns "skipped" so the next polling cycle
            # picks it back up once an approval (or rejection) lands.
            if self._is_gate_configured("pre-pr"):
                gate = self._check_approval_gate(issue_key, "pre-pr")
                if gate == "pending":
                    self._remove_worktree(card_worktree)
                    return "skipped"
                if gate == "rejected":
                    self._remove_worktree(card_worktree)
                    return "failed"

            pr_body_file = Path(tempfile.mktemp(suffix=".pr-body.md"))
            try:
                pr_body_file.write_text(pr_body, encoding="utf-8")

                # Check for existing open PR on this branch
                pr_url = self._handle_pr(issue_key, title, branch_name, pr_body_file, pr_base=pr_base)
            finally:
                pr_body_file.unlink(missing_ok=True)

        # After push/PR, check if the PR has merge conflicts and resolve them
        if not self.config.dry_run:
            self._resolve_if_conflicting(
                issue_key, branch_name, effective_base, card_worktree,
            )

        self._transition(issue_key, "implemented")
        self._remove_worktree(card_worktree)
        return "success"

    def _extract_latest_review(self, comments: str) -> str:
        """Pull the most recent PR review section out of the card comments.

        The bounce comment includes a ``Review feedback:`` block — we want
        that block so the retry prompt has the actual reviewer findings to
        respond to. Falls back to the last bounce message when no review
        block is present.
        """
        if not comments:
            return ""
        marker = "Review feedback:"
        idx = comments.rfind(marker)
        if idx == -1:
            # No explicit review block — return the last bounce message
            bounce_idx = comments.rfind("Bounced by Sorta.Fit")
            if bounce_idx == -1:
                return comments[-4000:]  # last 4k chars as fallback
            return comments[bounce_idx:bounce_idx + 4000]
        return comments[idx:idx + 4000]

    def _render_and_run_claude_retry(
        self,
        category,
        extra_vars: dict,
        work_dir: str,
        card_key: str = "",
    ) -> tuple[int, str]:
        """Render the composed retry prompt and run Claude against it."""
        from sortafit.retry import render_retry_prompt
        from sortafit.runner_lib import emit_claude_usage
        prompt = render_retry_prompt(self.config.sorta_root, category, **extra_vars)

        prompt_file = Path(tempfile.mktemp(suffix=".prompt.md"))
        result_file = Path(tempfile.mktemp(suffix=".result.md"))
        try:
            prompt_file.write_text(prompt, encoding="utf-8")
            log_event("claude_started", self.config, runner_name=self.name)
            from sortafit.claude import run_claude
            rc = run_claude(prompt_file, result_file, work_dir, self.agent,
                            api_key=self.config.anthropic_api_key)
            log_event("claude_completed", self.config,
                      runner_name=self.name, exit_code=str(rc))
            if rc == 0:
                emit_claude_usage(self.config, self.name, card_key=card_key)
            if rc == 2:
                from sortafit.claude import get_rate_limit_reset
                from sortafit.utils import set_rate_limited
                set_rate_limited(self.config.sorta_root, get_rate_limit_reset())
                return rc, ""
            if rc != 0:
                return rc, ""
            result_text = result_file.read_text(encoding="utf-8") if result_file.exists() else ""
            return 0, result_text
        finally:
            prompt_file.unlink(missing_ok=True)
            result_file.unlink(missing_ok=True)

    def _resolve_if_conflicting(
        self, issue_key: str, branch_name: str, base_branch: str, worktree: str,
    ) -> None:
        """Check if the PR has merge conflicts. If so, merge the base branch
        locally, run Claude to resolve conflicts, and push the resolution as
        a separate commit. This keeps implementation and conflict resolution
        in distinct commits for human review.

        Best-effort — failures here are logged but don't fail the card since
        the implementation PR is already up.
        """
        # Give GitHub a moment to compute mergeable state after push
        time.sleep(2)

        # Check mergeable state via gh
        try:
            result = subprocess.run(
                [self._gh, "pr", "list", "--head", branch_name,
                 "--state", "open", "--json", "mergeable", "--jq", ".[0].mergeable"],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
                cwd=self._repo_root,
            )
            mergeable = result.stdout.strip()
        except Exception:
            return  # Can't check — skip silently

        if mergeable != "CONFLICTING":
            log_info(f"PR merges cleanly with {base_branch}.")
            return

        log_warn(f"PR has merge conflicts with {base_branch}. Attempting resolution...")

        # Fetch latest base
        subprocess.run(
            ["git", "-C", worktree, "fetch", "origin", base_branch],
            capture_output=True, text=True, encoding="utf-8",
        )

        # Start the merge — this will leave conflict markers in the worktree
        merge_result = subprocess.run(
            ["git", "-C", worktree, "merge", f"origin/{base_branch}", "--no-edit"],
            capture_output=True, text=True, encoding="utf-8",
        )

        if merge_result.returncode == 0:
            # Merged cleanly locally (GitHub state may have been stale) — push the merge commit
            subprocess.run(
                ["git", "-C", worktree, "push", "origin", branch_name],
                capture_output=True, text=True, encoding="utf-8",
            )
            log_info(f"Merge commit pushed for {issue_key}.")
            return

        # Verify we actually have conflicts (not some other merge failure)
        status_result = subprocess.run(
            ["git", "-C", worktree, "diff", "--name-only", "--diff-filter=U"],
            capture_output=True, text=True, encoding="utf-8",
        )
        conflicted_files = status_result.stdout.strip()
        if not conflicted_files:
            log_error(f"Merge with {base_branch} failed (not a conflict): {merge_result.stderr[:200]}")
            subprocess.run(
                ["git", "-C", worktree, "merge", "--abort"],
                capture_output=True, text=True, encoding="utf-8",
            )
            return

        log_info(f"Conflicts in: {conflicted_files}")
        log_info(f"Running Claude to resolve conflicts for {issue_key}...")

        rc, _ = self._render_and_run_claude("resolve_conflicts.md", {
            "CARD_KEY": issue_key,
            "BRANCH_NAME": branch_name,
            "BASE_BRANCH": base_branch,
        }, work_dir=worktree, card_key=issue_key)

        if rc == 2:
            subprocess.run(
                ["git", "-C", worktree, "merge", "--abort"],
                capture_output=True, text=True, encoding="utf-8",
            )
            # Don't raise — the implementation PR is already up, just log it
            log_warn(f"Rate limited during conflict resolution for {issue_key}. PR remains conflicting.")
            return

        if rc != 0:
            log_error(f"Claude failed to resolve conflicts for {issue_key}. PR remains conflicting.")
            subprocess.run(
                ["git", "-C", worktree, "merge", "--abort"],
                capture_output=True, text=True, encoding="utf-8",
            )
            return

        # Verify no unmerged files remain
        check = subprocess.run(
            ["git", "-C", worktree, "diff", "--name-only", "--diff-filter=U"],
            capture_output=True, text=True, encoding="utf-8",
        )
        if check.stdout.strip():
            log_error(f"Unresolved conflicts remain after Claude for {issue_key}. PR remains conflicting.")
            subprocess.run(
                ["git", "-C", worktree, "merge", "--abort"],
                capture_output=True, text=True, encoding="utf-8",
            )
            return

        # Push the conflict resolution commit
        push_result = subprocess.run(
            ["git", "-C", worktree, "push", "origin", branch_name],
            capture_output=True, text=True, encoding="utf-8",
        )
        if push_result.returncode == 0:
            log_info(f"Conflict resolution pushed for {issue_key}.")
        else:
            log_error(f"Failed to push conflict resolution for {issue_key}.")

    def _handle_pr(
        self, issue_key: str, title: str, branch_name: str, pr_body_file: Path,
        pr_base: str = "",
    ) -> str:
        """Create or update a PR. Returns the PR URL."""
        if not pr_base:
            pr_base = self.config.git_base_branch

        # Check for existing open PR on this branch
        existing_pr_url = ""
        try:
            result = subprocess.run(
                [self._gh, "pr", "list", "--head", branch_name,
                 "--state", "open", "--json", "url", "--jq", ".[0].url"],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
                cwd=self._repo_root,
            )
            existing_pr_url = result.stdout.strip()
            if existing_pr_url == "null":
                existing_pr_url = ""
        except Exception:
            pass

        if existing_pr_url:
            return self._update_existing_pr(issue_key, existing_pr_url, pr_body_file)
        else:
            return self._create_new_pr(issue_key, title, branch_name, pr_body_file, pr_base=pr_base)

    def _update_existing_pr(
        self, issue_key: str, pr_url: str, pr_body_file: Path,
    ) -> str:
        """Rework case -- update existing PR."""
        pr_edit_ok = False
        try:
            result = subprocess.run(
                [self._gh, "pr", "edit", pr_url, "--body-file", str(pr_body_file)],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
                cwd=self._repo_root,
            )
            pr_edit_ok = result.returncode == 0
        except Exception:
            log_warn(f"Failed to update PR body for {pr_url}")

        # Post rework comment
        try:
            subprocess.run(
                [self._gh, "pr", "comment", pr_url,
                 "--body", "Rework pushed by Sorta.Fit \u2014 ready for re-review"],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
                cwd=self._repo_root,
            )
        except Exception:
            log_warn(f"Failed to post rework comment on {pr_url}")

        if pr_edit_ok:
            log_info(f"PR updated: {pr_url}")
            self.adapter.add_comment(
                issue_key,
                f"PR updated: {pr_url} \u2014 Rework pushed by Sorta.Fit {self._timestamp()}",
            )
            log_event(
                "pr_updated", self.config,
                runner_name=self.name,
                card_key=issue_key, pr_url=pr_url,
            )
        else:
            log_warn("PR body update failed, but rework commits pushed to branch")
            self.adapter.add_comment(
                issue_key,
                f"Rework pushed to branch (PR body update failed): {pr_url} "
                f"\u2014 Sorta.Fit {self._timestamp()}",
            )
            log_event(
                "pr_updated", self.config,
                runner_name=self.name,
                card_key=issue_key, pr_url=pr_url,
            )

        return pr_url

    def _create_new_pr(
        self, issue_key: str, title: str, branch_name: str, pr_body_file: Path,
        pr_base: str,
    ) -> str:
        """Create a new PR with retry (GitHub may not have indexed the pushed ref yet)."""
        pr_url = ""
        pr_created = False

        for attempt in range(1, 4):
            try:
                result = subprocess.run(
                    [self._gh, "pr", "create",
                     "--title", f"{issue_key}: {title}",
                     "--body-file", str(pr_body_file),
                     "--base", pr_base,
                     "--head", branch_name],
                    capture_output=True, text=True, encoding="utf-8", timeout=60,
                    cwd=self._repo_root,
                )
                if result.returncode == 0:
                    pr_url = result.stdout.strip()
                    pr_created = True
                    break
                else:
                    pr_url = result.stdout + result.stderr
            except Exception as exc:
                pr_url = str(exc)

            if attempt < 3:
                log_warn(f"PR creation attempt {attempt} failed for {issue_key}, retrying in 5s...")
                time.sleep(5)

        if not pr_created:
            log_error(f"PR creation failed for {issue_key} after 3 attempts: {pr_url}")
            self.adapter.add_comment(
                issue_key,
                f"Sorta.Fit: branch pushed but PR creation failed on {self._timestamp()}. "
                f"Branch: {branch_name}",
            )
            return ""

        log_info(f"PR created: {pr_url}")
        self.adapter.add_comment(
            issue_key,
            f"PR opened: {pr_url} \u2014 Sorta.Fit {self._timestamp()}",
        )
        log_event(
            "pr_opened", self.config,
            runner_name=self.name,
            card_key=issue_key, pr_url=pr_url,
        )
        try:
            from sortafit.notifications import notify
            notify(
                self.config, "pr_opened",
                card_key=issue_key, card_title=title,
                runner_name=self.name, pr_url=pr_url,
            )
        except Exception:
            pass
        return pr_url

    def _remove_worktree(self, worktree_path: str) -> None:
        """Force-remove a git worktree."""
        try:
            subprocess.run(
                ["git", "-C", self._repo_root, "worktree", "remove", worktree_path, "--force"],
                capture_output=True, text=True, encoding="utf-8",
            )
        except Exception:
            pass
