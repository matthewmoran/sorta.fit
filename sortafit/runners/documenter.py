"""Sorta.Fit documenter runner -- generates and maintains project docs from card specs.

Port of runners/documenter.sh. Like the code runner but for docs: skip if already
documented -> setup worktree -> render documenter.md -> run Claude -> check commits ->
pre-push guardrails -> push + create PR -> transition.

All per-card state (resolved repo, branch, worktree) is local to
``process_card`` and passed explicitly, so parallel workers never act on each
other's repo.

The default routing keeps documented cards in their lane
(``RUNNER_DOCUMENTER_FROM == RUNNER_DOCUMENTER_TO``). So that those cards do
not use up every batch and starve new ones, the runner reads its lane through
``_PendingLaneView``, which hides cards already documented (remembered in
``.sorta/documenter-done.json``).
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

from sortafit.claude import CLAUDE_NONPROGRESS, get_last_blocker, get_last_stderr
from sortafit.comment_thread import CommentCollector, last_bot_comment_matches
from sortafit.deps import has_label_blockers
from sortafit.events import log_event
from sortafit.runners.base import BaseRunner, ClaudeRateLimited
from sortafit.runners.code import (
    claude_timed_out,
    fail_claude_timeout,
    fail_worktree_setup,
)
from sortafit.runner_lib import (
    WorktreeSetupError,
    enforce_diff_limits,
    enforce_protected_paths,
    fetch_base_branch,
    is_deterministically_blocked,
    missing_write_permissions,
    repo_git_lock,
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

# Comments that mark a card as already handled by the documenter.
DOCS_PR_OPENED = "Docs PR opened"
NO_DOCS_NEEDED = "no documentation changes needed"
WORKTREE_FAILED_PREFIX = "Sorta.Fit: worktree creation failed"

# Local cache of issue ids known to be documented (lane-scan shortcut).
DONE_CACHE_FILE = "documenter-done.json"

# Upper bound on lane pages scanned per cycle when looking for new cards.
_SCAN_PAGE_LIMIT = 20


def _is_documented(comments: object) -> bool:
    if not isinstance(comments, str):
        return False
    return DOCS_PR_OPENED in comments or NO_DOCS_NEEDED in comments


class _PendingLaneView:
    """Adapter view whose documenter lane lists only not-yet-documented cards.

    ``BaseRunner.run`` pages through ``get_cards_in_status`` and gives up after
    ``MAX_SKIP_RETRIES`` all-skipped batches. Serving the lane pre-filtered
    means documented cards never occupy a batch, so a new card behind any
    number of documented ones is still reached. Everything else is forwarded
    to the real adapter.
    """

    def __init__(self, adapter, runner: "DocumenterRunner") -> None:
        self._adapter = adapter
        self._runner = runner
        self._pending: list | None = None

    def get_cards_in_status(self, status: str, max_count: int = 10, start_at: int = 0) -> list:
        if status != self._runner.from_status:
            return self._adapter.get_cards_in_status(status, max_count, start_at)
        if self._pending is None:
            self._pending = self._runner._scan_pending(self._adapter, status, max_count)
        return self._pending[start_at:start_at + max_count]

    def __getattr__(self, name: str):
        return getattr(self._adapter, name)


class DocumenterRunner(BaseRunner):
    name = "documenter"
    supports_parallel = True

    def __init__(self, config, adapter) -> None:
        super().__init__(config, adapter)
        self._gh = find_gh()

    def run(self) -> int:
        """Run the lane through ``_PendingLaneView``, then clean up worktrees.

        The pre-loop ``git fetch`` was removed — multi-repo routing means
        we don't yet know which repo to fetch until each card resolves.
        ``process_card`` does a per-card fetch against the resolved repo.
        """
        real_adapter = self.adapter
        self.adapter = _PendingLaneView(real_adapter, self)
        try:
            cards = super().run()
        finally:
            self.adapter = real_adapter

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

    # ------------------------------------------------------------------
    # Lane scan (documented cards never fill a batch)
    # ------------------------------------------------------------------

    def _done_cache_path(self) -> Path:
        return Path(self.config.sorta_root) / ".sorta" / DONE_CACHE_FILE

    def _done_key(self, issue_id) -> str:
        """Cache key for an issue id: ``<adapter>:<project key>:<id>``.

        Issue ids are only unique per board/project (Jira ids are numeric,
        GitHub issue numbers restart per repo), so entries are scoped; an id
        remembered for another adapter or project never hides a card.
        """
        adapter = getattr(self.config, "board_adapter", "") or ""
        project = getattr(self.config, "board_project_key", "") or ""
        return f"{adapter}:{project}:{issue_id}"

    def _load_done(self) -> tuple[set[str], bool]:
        """Scoped entries in the cache file (any adapter/project), plus
        whether the file held legacy entries that should be dropped.

        Bare ids written before entries were scoped carry no adapter/project,
        so they are ignored (the card is re-checked once via its comments)
        and dropped on the next save.
        """
        try:
            data = json.loads(self._done_cache_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return set(), False
        if not isinstance(data, list):
            return set(), False
        entries = {str(item) for item in data}
        scoped = {item for item in entries if ":" in item}
        return scoped, scoped != entries

    def _save_done(self, done: set[str]) -> None:
        path = self._done_cache_path()
        tmp_name = ""
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(sorted(done), handle)
            os.replace(tmp_name, path)
            tmp_name = ""
        except OSError as exc:
            log_warn(f"Could not update {path}: {exc}")
        finally:
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    def _scan_pending(self, adapter, status: str, page_size: int) -> list:
        """Collect not-yet-documented card ids from the lane.

        Stops once enough cards are found to fill every batch ``BaseRunner``
        may try this cycle, or after ``_SCAN_PAGE_LIMIT`` pages. Cards found
        documented are remembered so later cycles skip them without an API
        call.
        """
        page_size = max(1, page_size)
        need = page_size * max(1, self.config.max_skip_retries)
        done, had_legacy = self._load_done()
        before = len(done)
        pending: list = []
        offset = 0
        for _ in range(_SCAN_PAGE_LIMIT):
            try:
                ids = adapter.get_cards_in_status(status, page_size, offset)
            except Exception as exc:
                log_warn(f"Documenter lane scan failed: {exc}")
                break
            if not ids:
                break
            for issue_id in ids:
                key = self._done_key(issue_id)
                if key in done:
                    continue
                if self._card_is_documented(adapter, issue_id):
                    done.add(key)
                    continue
                pending.append(issue_id)
            if len(pending) >= need or len(ids) < page_size:
                break
            offset += page_size
        if len(done) != before or had_legacy:
            self._save_done(done)
        return pending

    @staticmethod
    def _card_is_documented(adapter, issue_id) -> bool:
        try:
            key = adapter.get_card_key(issue_id)
            return _is_documented(adapter.get_card_comments(key))
        except Exception:
            # Let process_card surface the adapter problem.
            return False

    # ------------------------------------------------------------------
    # Main flow
    # ------------------------------------------------------------------

    def process_card(self, issue_key: str) -> str:
        try:
            title = self.adapter.get_card_title(issue_key)
        except Exception:
            log_warn(f"Failed to fetch title for {issue_key}. Skipping.")
            return "skipped"

        # Resolve the target repo for this card before any git operation.
        # Failure to fetch labels surfaces as a warning inside the helper
        # and falls back to ``config.target_repo``. The result stays local.
        repo_label, repo_root = resolve_repo_label_and_path(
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
        if not isinstance(bot_history, str):
            bot_history = ""

        # Skip if already documented
        if DOCS_PR_OPENED in bot_history:
            log_info(f"{issue_key} already documented. Skipping.")
            return "skipped"
        if NO_DOCS_NEEDED in bot_history:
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
        missing = missing_write_permissions(repo_root, self.config)
        if missing:
            log_error(
                f"Claude lacks {'/'.join(missing)} permission for "
                f"{repo_root}; failing {issue_key} loudly."
            )
            self._last_failure_category = "permissions"
            self._last_failure_detail = (
                f"Claude lacks {'/'.join(missing)} permission for "
                f"{repo_root} in headless mode."
            )
            self._fail_deterministic(
                issue_key,
                write_permission_error_message(repo_root, missing),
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
            issue_key, self.adapter, self.config, repo_root,
            repo_label=repo_label,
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
        # right remote before ``setup_worktree`` branches off. Serialized per
        # repository so parallel workers never collide on the ref update.
        log_info(f"Fetching latest {self.config.git_base_branch}...")
        fetch_result = fetch_base_branch(repo_root, self.config.git_base_branch)
        if fetch_result.returncode != 0:
            log_warn(
                f"Could not fetch origin/{self.config.git_base_branch} "
                f"for {issue_key}."
            )
            return "failed"

        branch_slug = slugify(title)
        # Worktrees are created under the resolved target repo so Claude runs
        # from the target, not sorta.fit. The repo label stays in the branch
        # name (multi-repo) so two repos never collide on a shared docs branch.
        card_worktree_dir = str(Path(repo_root) / ".worktrees")
        if repo_label:
            branch_name = f"claude/{repo_label}/{issue_key}-docs-{branch_slug}"
        else:
            branch_name = f"claude/{issue_key}-docs-{branch_slug}"

        # Setup worktree
        try:
            card_worktree = setup_worktree(
                issue_key, branch_name, repo_root,
                card_worktree_dir, self.config,
                base_ref=base_ref,
            )
        except WorktreeSetupError as exc:
            # Setup failed with an actionable reason (dependency install,
            # or origin/<branch> conflicting with the local branch). Post it
            # and park the card: the same setup would fail every cycle.
            return fail_worktree_setup(self, issue_key, exc)
        except Exception:
            card_worktree = None

        if not card_worktree:
            log_error(f"Worktree creation failed for {issue_key}")
            self._last_failure_detail = "worktree creation failed"
            if self.config.dry_run:
                self._dry_run_log(issue_key, "add_comment",
                                  comment="worktree creation failed")
            elif last_bot_comment_matches(bot_history, WORKTREE_FAILED_PREFIX):
                log_info(f"{issue_key}: worktree failure already reported; not re-posting.")
            else:
                self.adapter.add_comment(
                    issue_key,
                    f"{WORKTREE_FAILED_PREFIX} on {self._timestamp()}.",
                )
            # The failed ``card_processed`` event is emitted by BaseRunner.
            return "failed"

        try:
            return self._document(
                issue_key, title, description, comments,
                repo_root=repo_root,
                worktree=card_worktree,
                branch_name=branch_name,
                effective_base=effective_base,
                pr_base=pr_base,
            )
        finally:
            self._remove_worktree(card_worktree, repo_root)

    def _document(
        self,
        issue_key: str,
        title: str,
        description: str,
        comments: str,
        *,
        repo_root: str,
        worktree: str,
        branch_name: str,
        effective_base: str,
        pr_base: str,
    ) -> str:
        """Run Claude in ``worktree`` and ship the docs. The caller removes the
        worktree in a ``finally`` block, whatever happens here."""
        rc, documentation_result = self._render_and_run_claude("documenter.md", {
            "CARD_KEY": issue_key,
            "CARD_TITLE": title,
            "CARD_DESCRIPTION": description,
            "CARD_COMMENTS": comments,
            "BRANCH_NAME": branch_name,
            "BASE_BRANCH": effective_base,
            "DOCS_DIR": self.config.docs_dir,
            "DOCS_ORGANIZE_BY": self.config.docs_organize_by,
        }, work_dir=worktree, card_key=issue_key)

        if rc == 2:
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
            return "failed"

        stderr = get_last_stderr() if rc != 0 else ""
        if claude_timed_out(rc, stderr):
            # Killed by CLAUDE_TIMEOUT_MINUTES: the next cycle would hit the
            # same limit, so park the card until the operator raises it.
            return fail_claude_timeout(self, issue_key, stderr)

        if rc != 0:
            log_error(f"Claude failed for {issue_key}")
            self._last_failure_detail = (
                (stderr or "").strip() or f"Claude exited {rc}"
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
            return "failed"

        # Check for commits. Earlier unpushed docs commits on the branch count
        # too: they are pushed on this run.
        try:
            result = subprocess.run(
                ["git", "-C", repo_root, "log",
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
                                  comment=NO_DOCS_NEEDED)
            else:
                self.adapter.add_comment(
                    issue_key,
                    f"Sorta.Fit: {NO_DOCS_NEEDED} on {self._timestamp()}.",
                )
            self._transition(issue_key, "documented")
            return "success"

        log_info(f"{commit_count} commit(s) on branch.")

        if self.config.dry_run:
            log_info(f"[DRY-RUN] Would push branch {branch_name} to origin")
            self._dry_run_log(issue_key, "push", branch=branch_name)
            log_info(f"[DRY-RUN] Would create PR for {issue_key}")
            self._dry_run_log(issue_key, "pr_create",
                              branch=branch_name, base=pr_base)
            self._transition(issue_key, "documented")
            return "success"

        if self._guardrails_block(issue_key, repo_root, f"origin/{effective_base}", branch_name):
            return "failed"

        # Push branch to remote (``push -u`` updates the shared
        # remote-tracking ref and config, so hold the per-repo lock).
        with repo_git_lock(repo_root):
            push_result = subprocess.run(
                ["git", "-C", worktree, "push", "-u", "origin", branch_name],
                capture_output=True, text=True, encoding="utf-8",
            )
        if push_result.returncode != 0:
            log_error(f"Failed to push branch {branch_name} for {issue_key}")
            self._last_failure_detail = f"push of {branch_name} failed"
            self.adapter.add_comment(
                issue_key,
                f"Sorta.Fit: push failed on {self._timestamp()}. Branch: {branch_name}",
            )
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

        fd, body_name = tempfile.mkstemp(suffix=".pr-body.md")
        os.close(fd)
        pr_body_file = Path(body_name)
        try:
            pr_body_file.write_text(pr_body, encoding="utf-8")
            result = subprocess.run(
                [self._gh, "pr", "create",
                 "--title", f"{issue_key}: docs -- {title}",
                 "--body-file", str(pr_body_file),
                 "--base", pr_base,
                 "--head", branch_name],
                capture_output=True, text=True, encoding="utf-8", timeout=60,
                cwd=repo_root,
            )
        finally:
            pr_body_file.unlink(missing_ok=True)

        lines = [l.strip() for l in (result.stdout or "").splitlines() if l.strip()]
        pr_url = lines[-1] if lines else ""
        if result.returncode != 0 or not pr_url:
            pr_output = (result.stdout or "") + (result.stderr or "")
            log_error(f"PR creation failed for {issue_key}: {pr_output}")
            self._last_failure_detail = "docs branch pushed but no PR could be opened"
            self.adapter.add_comment(
                issue_key,
                f"Sorta.Fit: branch pushed but PR creation failed on {self._timestamp()}. "
                f"Branch: {branch_name}",
            )
            # Leave the card where it is so the next cycle retries the PR.
            return "failed"

        log_info(f"PR created: {pr_url}")
        log_event(
            "pr_opened", self.config,
            runner_name=self.name,
            card_key=issue_key, pr_url=pr_url,
        )

        self.adapter.add_comment(
            issue_key,
            f"{DOCS_PR_OPENED}: {pr_url} -- Sorta.Fit {self._timestamp()}",
        )

        self._transition(issue_key, "documented")
        return "success"

    def _guardrails_block(
        self, issue_key: str, repo_root: str, base_ref: str, branch: str,
    ) -> bool:
        """Protected-path and diff-size checks. A violation is deterministic —
        rerunning Claude produces the same diff — so the card is parked with
        the block marker until a human replies."""
        collector = CommentCollector(self.adapter)
        blocked = enforce_protected_paths(
            repo_root, base_ref, branch, self.config, collector, issue_key, self.name,
        ) or enforce_diff_limits(
            repo_root, base_ref, branch, self.config, collector, issue_key, self.name,
        )
        if not blocked:
            return False
        message = "\n\n".join(collector.comments) or (
            f"Sorta.Fit: pre-push checks failed for {branch} on {self._timestamp()}."
        )
        self._last_failure_category = "guardrail"
        self._last_failure_detail = message
        self._fail_deterministic(
            issue_key,
            f"{message}\n\nNothing was pushed. Fix the branch (or adjust "
            f"GIT_PROTECTED_PATHS / MAX_DIFF_FILES / MAX_DIFF_LINES) and reply "
            f"with a `---` note to retry.",
        )
        return True

    def _remove_worktree(self, worktree_path: str, repo_root: str = "") -> None:
        """Force-remove a git worktree."""
        cwd = repo_root or self.config.target_repo
        try:
            subprocess.run(
                ["git", "-C", cwd, "worktree", "remove", worktree_path, "--force"],
                capture_output=True, text=True, encoding="utf-8",
            )
        except Exception:
            pass
