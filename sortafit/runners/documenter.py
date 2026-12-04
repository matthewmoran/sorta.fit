"""Sorta.Fit documenter runner -- generates and maintains project docs from card specs.

Port of runners/documenter.sh. Like the code runner but for docs: skip if already
documented -> setup worktree -> render documenter.md -> run Claude -> check commits ->
push + create PR -> transition.
"""
from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

from sortafit.claude import CLAUDE_NONPROGRESS, get_last_blocker, get_last_stderr
from sortafit.deps import has_label_blockers
from sortafit.events import log_event
from sortafit.runners.base import BaseRunner, ClaudeRateLimited
from sortafit.runner_lib import (
    SetupCommandError,
    enforce_diff_limits,
    enforce_protected_paths,
    is_deterministically_blocked,
    missing_write_permissions,
    resolve_chain_base,
    resolve_repo_label_and_path,
    setup_worktree,
    write_permission_error_message,
)
from sortafit.utils import (
    find_gh,
    log_error,
    log_info,
    log_step,
    log_warn,
    slugify,
)


class DocumenterRunner(BaseRunner):
    name = "documenter"
    supports_parallel = True

    def __init__(self, config, adapter) -> None:
        super().__init__(config, adapter)
        self._gh = find_gh()
        # Per-card resolution: ``self._repo_root`` and ``self._repo_label``
        # are assigned in ``process_card`` after consulting
        # ``resolve_repo_label_and_path``.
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
        # Failure to fetch labels surfaces as a warning inside the helper
        # and falls back to ``config.target_repo``.
        self._repo_label, self._repo_root = resolve_repo_label_and_path(
            issue_key, self.adapter, self.config,
        )

        try:
            description = self._get_card_description(issue_key)
        except Exception:
            log_warn(f"Failed to fetch description for {issue_key}. Skipping.")
            return "skipped"

        # Read the full comment thread (bot comments included) to detect
        # whether we've already documented this card in a prior cycle.
        try:
            bot_history = self._get_card_comments(issue_key)
        except Exception:
            log_warn(f"Failed to fetch comments for {issue_key}. Skipping.")
            return "skipped"

        # Skip if already documented
        if "Docs PR opened" in bot_history:
            log_info(f"{issue_key} already documented. Skipping.")
            return "skipped"
        if "no documentation changes needed" in bot_history:
            log_info(f"{issue_key} already checked -- no docs needed. Skipping.")
            return "skipped"

        # Deterministic-failure guard (failure modes 2-4). If a prior cycle
        # blocked this card for a reason that will repeat identically and no
        # human has replied with a ``---`` note since, skip instead of
        # re-running the same failure. ``bot_history`` is the unfiltered thread.
        if is_deterministically_blocked(bot_history):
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

        # Fetch the slimmer prompt-ready view.
        try:
            comments = self._get_card_comments(issue_key, for_prompt=True)
        except Exception:
            log_warn(f"Failed to fetch comments for {issue_key}. Skipping.")
            return "skipped"

        log_step(f"Documenting: {issue_key} -- {title}")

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
        # (multi-repo) so two repos never collide on a shared docs branch.
        card_worktree_dir = str(Path(self._repo_root) / ".worktrees")
        if self._repo_label:
            branch_name = f"claude/{self._repo_label}/{issue_key}-docs-{branch_slug}"
        else:
            branch_name = f"claude/{issue_key}-docs-{branch_slug}"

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
            # empty toolchain.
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

        # Run Claude in worktree
        rc, documentation_result = self._render_and_run_claude("documenter.md", {
            "CARD_KEY": issue_key,
            "CARD_TITLE": title,
            "CARD_DESCRIPTION": description,
            "CARD_COMMENTS": comments,
            "BRANCH_NAME": branch_name,
            "BASE_BRANCH": effective_base,
            "DOCS_DIR": self.config.docs_dir,
            "DOCS_ORGANIZE_BY": self.config.docs_organize_by,
        }, work_dir=card_worktree, card_key=issue_key)

        if rc == 2:
            self._remove_worktree(card_worktree)
            raise ClaudeRateLimited()

        if rc == CLAUDE_NONPROGRESS:
            # The model stalled (repeated the same message with no writes).
            # Surface its own stated blocker and mark deterministic so the card
            # isn't retried until a human intervenes.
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
            self._last_failure_detail = (
                get_last_stderr().strip() or f"Claude exited {rc}"
            )
            if self.config.dry_run:
                self._dry_run_log(issue_key, "add_comment",
                                  comment="documentation generation failed")
            else:
                self.adapter.add_comment(
                    issue_key,
                    f"Sorta.Fit: documentation generation failed on {self._timestamp()}. "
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
            log_warn(f"No commits on branch for {issue_key} -- no documentation changes needed.")
            if self.config.dry_run:
                self._dry_run_log(issue_key, "add_comment",
                                  comment="no documentation changes needed")
            else:
                self.adapter.add_comment(
                    issue_key,
                    f"Sorta.Fit: no documentation changes needed on {self._timestamp()}.",
                )
            self._transition(issue_key, "documented")
            self._remove_worktree(card_worktree)
            return "success"

        log_info(f"{commit_count} commit(s) on branch.")

        if self.config.dry_run:
            log_info(f"[DRY-RUN] Would push branch {branch_name} to origin")
            self._dry_run_log(issue_key, "push", branch=branch_name)
            log_info(f"[DRY-RUN] Would create PR for {issue_key}")
            self._dry_run_log(issue_key, "pr_create",
                              branch=branch_name, base=pr_base)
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

            # Create PR
            pr_body = (
                f"## {issue_key}: {title} -- Documentation\n\n"
                f"### Documentation Changes\n"
                f"{documentation_result}\n\n"
                f"### Review Checklist\n"
                f"- [ ] Documentation is accurate and matches the feature spec\n"
                f"- [ ] Existing docs updated where appropriate (not duplicated)\n"
                f"- [ ] File placement follows `{self.config.docs_dir}` convention\n\n"
                f"---\n"
                f"Automated by Sorta.Fit"
            )

            pr_body_file = Path(tempfile.mktemp(suffix=".pr-body.md"))
            try:
                pr_body_file.write_text(pr_body, encoding="utf-8")

                result = subprocess.run(
                    [self._gh, "pr", "create",
                     "--title", f"{issue_key}: docs -- {title}",
                     "--body-file", str(pr_body_file),
                     "--base", pr_base,
                     "--head", branch_name],
                    capture_output=True, text=True, encoding="utf-8", timeout=60,
                    cwd=self._repo_root,
                )
            finally:
                pr_body_file.unlink(missing_ok=True)

            if result.returncode != 0:
                pr_output = result.stdout + result.stderr
                log_error(f"PR creation failed for {issue_key}: {pr_output}")
                self.adapter.add_comment(
                    issue_key,
                    f"Sorta.Fit: branch pushed but PR creation failed on {self._timestamp()}. "
                    f"Branch: {branch_name}",
                )
                self._transition(issue_key, "documented")
                self._remove_worktree(card_worktree)
                return "failed"

            pr_url = result.stdout.strip()
            log_info(f"PR created: {pr_url}")
            log_event(
                "pr_opened", self.config,
                runner_name=self.name,
                card_key=issue_key, pr_url=pr_url,
            )

            self.adapter.add_comment(
                issue_key,
                f"Docs PR opened: {pr_url} -- Sorta.Fit {self._timestamp()}",
            )

        self._transition(issue_key, "documented")
        self._remove_worktree(card_worktree)
        return "success"

    def _remove_worktree(self, worktree_path: str) -> None:
        """Force-remove a git worktree."""
        try:
            subprocess.run(
                ["git", "-C", self._repo_root, "worktree", "remove", worktree_path, "--force"],
                capture_output=True, text=True, encoding="utf-8",
            )
        except Exception:
            pass
