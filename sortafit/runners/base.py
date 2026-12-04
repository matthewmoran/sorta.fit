"""Sorta.Fit base runner -- extracts the shared loop pattern from all bash runners."""
from __future__ import annotations

import os
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path

from sortafit.claude import get_rate_limit_reset, run_claude
from sortafit.config import Config
from sortafit.events import log_event
from sortafit.prompt_versioning import snapshot_prompt
from sortafit.queue import CardQueue
from sortafit.utils import log_error, log_info, log_step, log_warn, render_template, set_rate_limited


# Runners whose Claude run only *returns text* that Sorta writes to the board.
# They run in the user's real target repo root (no worktree), so Claude gets
# no file-writing tools and no branch-/history-changing git commands there,
# whatever the target repo's own settings would allow.
READ_ONLY_RUNNERS = frozenset({"refine", "architect", "triage", "review"})

# Passed as ``--disallowedTools`` for every other runner that lets Claude
# write (code, documenter): the runner itself pushes, after its guardrails,
# the dry-run check and the approval gate, so Claude must never push --
# even when the target repo's settings still allow it.
NO_PUSH_DISALLOWED_TOOLS: tuple[str, ...] = ("Bash(git push:*)",)

# Passed as ``--disallowedTools`` for READ_ONLY_RUNNERS (mirrors the
# refiner/architect/triager/reviewer agent definitions).
READ_ONLY_DISALLOWED_TOOLS: tuple[str, ...] = (
    "Write",
    "Edit",
    "MultiEdit",
    "NotebookEdit",
    "Bash(git add:*)",
    "Bash(git commit:*)",
    "Bash(git push:*)",
    "Bash(git pull:*)",
    "Bash(git checkout:*)",
    "Bash(git switch:*)",
    "Bash(git restore:*)",
    "Bash(git reset:*)",
    "Bash(git stash:*)",
    "Bash(git merge:*)",
    "Bash(git rebase:*)",
    "Bash(git clean:*)",
    "Bash(git worktree:*)",
)


def _new_temp_file(suffix: str) -> Path:
    """Create an empty temp file safely (``mkstemp``, no name race)."""
    fd, name = tempfile.mkstemp(suffix=suffix)
    os.close(fd)
    return Path(name)


class ClaudeRateLimited(Exception):
    """Raised when Claude returns exit code 2 (rate limited)."""

    def __init__(self, reset_epoch: int | None = None):
        self.reset_epoch = reset_epoch
        super().__init__()


class BaseRunner(ABC):
    """Abstract base runner implementing the shared batch loop.

    Every bash runner follows the same pattern:
      1. Log runner_started
      2. Outer while-true with skip-retry: fetch batch -> inner loop -> skip-retry if no cards processed
      3. For each card: get key, title, description, comments -> process -> transition -> log event
      4. Log runner_completed

    Subclasses override ``process_card`` (and optionally ``_predict_files``
    for parallel conflict detection) to implement runner-specific logic.
    """

    name: str = ""

    # Subclasses set this to True to opt into parallel-card dispatch when
    # ``config.max_concurrent_cards > 1``. Only worktree-isolated runners
    # (``code``, ``documenter``) are safe to run in parallel because every
    # card needs its own filesystem checkout.
    supports_parallel: bool = False

    # Sentinel marking "thread-local cache is empty" so that an empty string
    # (a card with no description/comments) is still treated as a valid
    # cached value rather than a cache miss.
    _CACHE_MISS = object()

    def __init__(self, config: Config, adapter) -> None:
        self.config = config
        self.adapter = adapter
        # Thread-local so per-card failure category set inside ``process_card``
        # in worker thread A is never observed by worker thread B. Each thread
        # gets its own slot; the sequential path uses the main thread's slot.
        self._failure_category_tls = threading.local()
        # Thread-local cache populated by the parallel dispatcher with the
        # description/comments it already fetched for predict_modified_files,
        # so the runner's process_card can reuse them instead of fetching
        # the same fields a second time. The sequential path leaves the
        # slots empty, so adapter calls go through unchanged.
        self._card_cache_tls = threading.local()
        # Thread-local "which card is this thread working, and has its
        # card_picked_up notification gone out" (see _mark_card_started).
        self._pickup_tls = threading.local()

    @property
    def _last_failure_category(self) -> str:
        return getattr(self._failure_category_tls, "value", "")

    @_last_failure_category.setter
    def _last_failure_category(self, value: str) -> None:
        self._failure_category_tls.value = value

    @property
    def _last_failure_detail(self) -> str:
        """Human-readable reason for the last failure (Claude stderr, the
        non-progress blocker, the setup error). Thread-local, mirroring
        ``_last_failure_category``, so parallel workers never cross wires.
        Surfaced in the failed ``card_processed`` event and
        ``.sorta/failures.log`` by ``_emit_card_failed``.
        """
        return getattr(self._failure_category_tls, "detail", "")

    @_last_failure_detail.setter
    def _last_failure_detail(self, value: str) -> None:
        self._failure_category_tls.detail = value

    def _get_card_description(self, issue_key: str) -> str:
        """Fetch card description, reusing a thread-local cache when present.

        The parallel dispatcher pre-fetches description+comments to feed the
        file-overlap predictor; storing them under a thread-local lets the
        runner's ``process_card`` reuse the values instead of issuing a
        second board API call. The sequential path bypasses the cache.
        """
        cached = getattr(self._card_cache_tls, "description", self._CACHE_MISS)
        if cached is not self._CACHE_MISS:
            return cached
        return self.adapter.get_card_description(issue_key)

    def _get_card_comments(self, issue_key: str, for_prompt: bool = False) -> str:
        """Fetch card comments, reusing a thread-local cache when present.

        The parallel pre-fetcher caches the *unfiltered* comments so the
        predictor still sees bot-authored architect-plan pings. When the
        runner asks for the prompt-friendly form (``for_prompt=True``,
        bot bookkeeping comments and ``Date:`` lines stripped), bypass
        the cache and fetch fresh — re-filtering an already-formatted
        string locally is fragile and adapter-specific.
        """
        if not for_prompt:
            cached = getattr(self._card_cache_tls, "comments", self._CACHE_MISS)
            if cached is not self._CACHE_MISS:
                return cached
        return self.adapter.get_card_comments(issue_key, for_prompt=for_prompt)

    def _set_card_cache(self, description, comments) -> None:
        """Stash description/comments for the current thread.

        ``None`` means the parallel fetch failed for that field -- the
        runner falls back to a fresh adapter call (and may surface the
        adapter exception via its existing skip/skip-warn path).
        """
        if description is None:
            self._card_cache_tls.description = self._CACHE_MISS
        else:
            self._card_cache_tls.description = description
        if comments is None:
            self._card_cache_tls.comments = self._CACHE_MISS
        else:
            self._card_cache_tls.comments = comments

    def _clear_card_cache(self) -> None:
        self._card_cache_tls.description = self._CACHE_MISS
        self._card_cache_tls.comments = self._CACHE_MISS

    # -- Properties derived from config using self.name --

    @property
    def from_status(self) -> str:
        return getattr(self.config, f"runner_{self.name}_from", "")

    @property
    def to_status(self) -> str:
        return getattr(self.config, f"runner_{self.name}_to", "")

    @property
    def max_cards(self) -> int:
        return getattr(self.config, f"max_cards_{self.name}", 5)

    @property
    def agent(self) -> str:
        return getattr(self.config, f"runner_{self.name}_agent", "") or self.config.claude_agent

    # -- Main loop --

    def run(self) -> int:
        """Execute the runner loop. Returns total cards processed."""
        log_info(f"{self.name.capitalize()}: checking {self.from_status} lane...")
        log_event("runner_started", self.config, runner_name=self.name)

        # Start every run from fresh board data. Cards read on the side
        # (dependency checks, bounce scans, queue scoring) would otherwise
        # stay cached for the life of the process -- e.g. a blocker moved
        # to Done would keep blocking until restart.
        try:
            self.adapter.clear_cache()
        except Exception:
            pass

        self._snapshot_prompts()

        cards_processed = 0
        start_at = 0
        skip_retries = 0

        use_parallel = (
            self.supports_parallel
            and self.config.max_concurrent_cards > 1
        )

        while True:
            issue_ids = self.adapter.get_cards_in_status(
                self.from_status, self.max_cards, start_at
            )

            issue_ids = self._maybe_reorder(issue_ids)

            if not issue_ids:
                if start_at == 0:
                    log_info(f"No cards in {self.from_status}. Nothing to {self.name}.")
                break

            if use_parallel:
                batch_processed = self._run_batch_parallel(issue_ids)
            else:
                batch_processed = self._run_batch_sequential(issue_ids)
            cards_processed += batch_processed

            if batch_processed > 0:
                break

            skip_retries += 1
            if skip_retries >= self.config.max_skip_retries:
                log_info(
                    f"Reached max skip retries ({self.config.max_skip_retries}). Moving on."
                )
                break

            start_at += self.max_cards
            log_info(
                f"All cards skipped in batch. Fetching next batch "
                f"(retry {skip_retries}/{self.config.max_skip_retries})..."
            )

        log_event(
            "runner_completed", self.config,
            runner_name=self.name,
            cards_processed=str(cards_processed),
        )
        return cards_processed

    # -- Sequential batch processing (preserves pre-feature behavior) --

    def _run_batch_sequential(self, issue_ids: list) -> int:
        batch_processed = 0
        for issue_id in issue_ids:
            try:
                issue_key = self.adapter.get_card_key(issue_id)
            except Exception:
                log_warn(f"Failed to fetch key for issue {issue_id}. Skipping.")
                continue

            self._last_failure_category = ""
            self._last_failure_detail = ""
            self._begin_card(issue_key)

            try:
                try:
                    outcome = self.process_card(issue_key)
                except ClaudeRateLimited:
                    raise
                except Exception as exc:
                    log_error(f"Unexpected error processing {issue_key}: {exc}")
                    if not self._last_failure_detail:
                        self._last_failure_detail = str(exc)
                    self._mark_card_started(issue_key)
                    self._emit_card_failed(issue_key)
                    self._notify_runner_error(issue_key, exc)
                    continue

                if outcome != "skipped":
                    # Worked (not merely skipped): announce the pickup if
                    # the runner didn't already (no Claude run, e.g. merge).
                    self._mark_card_started(issue_key)

                if outcome == "skipped":
                    log_event(
                        "card_processed", self.config,
                        runner_name=self.name,
                        card_key=issue_key, outcome="skipped",
                    )
                    continue

                if outcome == "failed":
                    self._emit_card_failed(issue_key)
                    continue

                log_event(
                    "card_processed", self.config,
                    runner_name=self.name,
                    card_key=issue_key, outcome="success",
                )
                batch_processed += 1
            finally:
                # Drop cached adapter state for this card so the next
                # cycle / runner does not serve a stale read.
                try:
                    self.adapter.clear_cache(issue_key)
                except Exception:
                    pass
        return batch_processed

    # -- Parallel batch processing --

    def _run_batch_parallel(self, issue_ids: list) -> int:
        from sortafit.concurrency import _DispatchOutcome, dispatch_cards

        def fetch(issue_id: object):
            try:
                issue_key = self.adapter.get_card_key(issue_id)
            except Exception:
                log_warn(f"Failed to fetch key for issue {issue_id}. Skipping.")
                return None
            description, comments = self._fetch_card_content_for_predict(issue_key)
            # ``None`` (no ``## Relevant Files`` block) means "unknown": the
            # dispatcher serializes the card against all in-flight cards.
            predicted = self._predict_files(issue_key, description, comments)
            return {
                "issue_key": issue_key,
                "predicted_files": predicted,
                "description": description,
                "comments": comments,
            }

        def process_one(issue_key: str, fetch_result: dict) -> _DispatchOutcome:
            # Stash the prefetched description/comments in this thread's
            # cache so process_card's adapter calls (via the helpers below)
            # can reuse them instead of re-fetching.
            self._set_card_cache(
                fetch_result.get("description"),
                fetch_result.get("comments"),
            )
            self._last_failure_category = ""
            self._last_failure_detail = ""
            self._begin_card(issue_key)
            try:
                outcome = self.process_card(issue_key)
            except ClaudeRateLimited:
                # Don't emit a card_processed event for rate-limited work
                # -- the card hasn't actually been processed and the loop's
                # rate-limit handling will retry it later.
                raise
            except Exception as exc:
                log_error(f"Unexpected error processing {issue_key}: {exc}")
                if not self._last_failure_detail:
                    self._last_failure_detail = str(exc)
                self._mark_card_started(issue_key)
                # Emit the event from the worker so it lands on disk even
                # if a sibling worker raises ClaudeRateLimited and
                # dispatch_cards re-raises before _run_batch_parallel sees
                # the outcome list.
                category = self._emit_card_failed(issue_key)
                self._notify_runner_error(issue_key, exc)
                return _DispatchOutcome(issue_key, "failed", category)
            finally:
                self._clear_card_cache()
                # Drop cached adapter state for this card so the next
                # cycle / runner does not serve a stale read.
                try:
                    self.adapter.clear_cache(issue_key)
                except Exception:
                    pass

            if outcome != "skipped":
                self._mark_card_started(issue_key)

            if outcome == "failed":
                category = self._emit_card_failed(issue_key)
                return _DispatchOutcome(issue_key, "failed", category)

            self._last_failure_category = ""
            self._last_failure_detail = ""
            log_event(
                "card_processed", self.config,
                runner_name=self.name,
                card_key=issue_key, outcome=outcome,
            )
            return _DispatchOutcome(issue_key, outcome, "")

        outcomes = dispatch_cards(
            issue_ids, self, self.config, fetch, process_one,
        )
        return sum(1 for r in outcomes if r.outcome == "success")

    def _fetch_card_content_for_predict(self, issue_key: str):
        """Fetch description+comments once for the parallel dispatch path.

        Returns ``(description, comments)`` -- each ``str`` on success or
        ``None`` when the adapter raised. The values are passed to
        ``predict_modified_files`` (where ``None`` is treated as missing
        input) and also stashed in the per-thread card cache so
        ``process_card`` can reuse them via ``_get_card_description`` /
        ``_get_card_comments``.

        Adapter exceptions are surfaced as warnings so an outage looks
        different from "card simply has no architect plan attached".
        """
        try:
            description = self.adapter.get_card_description(issue_key)
        except Exception as exc:
            log_warn(
                f"predict_modified_files: failed to fetch description for "
                f"{issue_key}: {exc}"
            )
            description = None
        try:
            comments = self.adapter.get_card_comments(issue_key)
        except Exception as exc:
            log_warn(
                f"predict_modified_files: failed to fetch comments for "
                f"{issue_key}: {exc}"
            )
            comments = None
        return description, comments

    def _predict_files(self, issue_key: str, description, comments):
        """Predict the file set a card is likely to touch (parallel dispatch).

        Parses the card's ``## Relevant Files`` block / ``Files:`` line
        (``runner_lib.predict_modified_files``). When ``CONFLICT_PREVENTION``
        is on, the implicit-conflict footprint (``conflict.card_footprint``:
        description path mentions, architect-plan files, history hook) is
        unioned in, so cards that mention the same files are serialized by
        the ``ConflictTracker``.

        ``description`` / ``comments`` are the already-fetched values (``None``
        when the fetch failed). Returns ``set[str]`` for a known file list or
        ``None`` for unknown. An unknown prediction stays unknown -- it is
        already serialized against everything, and stray path mentions must
        never relax that. Subclasses may override but must keep the contract.
        """
        from sortafit.runner_lib import predict_modified_files

        predicted = predict_modified_files(
            description if description is not None else "",
            comments if comments is not None else "",
        )
        if predicted is None or not getattr(self.config, "conflict_prevention", False):
            return predicted
        try:
            from sortafit.conflict import card_footprint
            return set(predicted) | card_footprint(
                issue_key, description or "", self.config,
            )
        except Exception as exc:  # noqa: BLE001 -- prediction must never kill dispatch
            log_warn(f"Conflict footprint failed for {issue_key}: {exc}")
            return predicted

    # -- Abstract method --

    @abstractmethod
    def process_card(self, issue_key: str) -> str:
        """Process a single card.

        Returns:
            "success" -- card was processed and should be counted
            "skipped" -- card was intentionally skipped (type filter, already processed, etc.)
            "failed"  -- card processing failed

        Raises:
            ClaudeRateLimited -- when Claude returns rate limit (breaks the batch loop)
        """

    # -- Helpers --

    def _resolve_prompt_path(self, template_name: str) -> Path:
        """Return the prompt template path, preferring the team cache.

        When ``cloud_config_sync`` has written a prompt override to
        ``<sorta_root>/.sorta/team-prompts/<name>``, that file wins
        over the bundled ``prompts/<name>``. Falling through to the
        bundled path keeps behaviour unchanged when the cache is
        absent (sync disabled, server returned no prompts).
        """
        cached = (
            Path(self.config.sorta_root)
            / ".sorta" / "team-prompts" / template_name
        )
        if cached.exists():
            return cached
        return Path(self.config.sorta_root) / "prompts" / template_name

    def _render_and_run_claude(
        self,
        template_name: str,
        extra_vars: dict[str, str],
        work_dir: str = "",
        card_key: str = "",
    ) -> tuple[int, str]:
        """Render a prompt template and run Claude.

        Args:
            template_name: Name of template file in prompts/ (e.g., "refine.md")
            extra_vars: Template variables to substitute (e.g., CARD_KEY, CARD_TITLE)
            work_dir: Optional working directory for Claude
            card_key: Card key associated with this run; included in the
                ``claude_usage`` event for cost-per-card attribution.

        The template resolves through ``_resolve_prompt_path`` (team-prompt
        cache first, the same path ``_snapshot_prompts`` versions). Claude
        runs with the ``CLAUDE_TIMEOUT_MINUTES`` wall-clock limit, and
        read-only runners (``READ_ONLY_RUNNERS``) get
        ``READ_ONLY_DISALLOWED_TOOLS``. Starting Claude counts as picking the
        card up (one ``card_picked_up`` notification per card).

        Returns:
            (return_code, result_text) -- rc is 0=success, 1=failure,
            2=rate_limit, 3=non-progress abort
        """
        from sortafit.runner_lib import claude_timeout_seconds, emit_claude_usage

        template_path = self._resolve_prompt_path(template_name)

        prompt = render_template(template_path, **extra_vars)

        prompt_file = _new_temp_file(".prompt.md")
        result_file = _new_temp_file(".result.md")
        # run_claude writes the result only on success; never read a stale
        # empty file as a result.
        result_file.unlink(missing_ok=True)

        try:
            prompt_file.write_text(prompt, encoding="utf-8")

            self._mark_card_started(card_key or None)
            log_event("claude_started", self.config, runner_name=self.name)

            start = time.monotonic()
            rc = run_claude(
                prompt_file, result_file, work_dir, self.agent,
                api_key=self.config.anthropic_api_key,
                timeout_seconds=claude_timeout_seconds(self.config),
                disallowed_tools=self._claude_disallowed_tools(),
            )

            log_event(
                "claude_completed", self.config,
                runner_name=self.name,
                duration_s=str(int(time.monotonic() - start)),
                exit_code=str(rc),
            )

            if rc == 0:
                emit_claude_usage(self.config, self.name, card_key=card_key)

            if rc == 2:
                # Rate limited -- write the rate file so the loop can sleep
                reset_epoch = get_rate_limit_reset()
                set_rate_limited(self.config.sorta_root, reset_epoch)
                return rc, ""

            if rc != 0:
                return rc, ""

            result_text = result_file.read_text(encoding="utf-8") if result_file.exists() else ""
            return 0, result_text
        finally:
            prompt_file.unlink(missing_ok=True)
            result_file.unlink(missing_ok=True)

    def _claude_disallowed_tools(self) -> list[str] | None:
        """``--disallowedTools`` for this runner's Claude runs, or ``None``."""
        if self.name in READ_ONLY_RUNNERS:
            return list(READ_ONLY_DISALLOWED_TOOLS)
        return list(NO_PUSH_DISALLOWED_TOOLS)

    def _snapshot_prompts(self) -> None:
        """Snapshot the runner's prompt template once per execution cycle.

        Called at the start of run() rather than per-card in _render_and_run_claude()
        to avoid redundant file I/O when processing multiple cards.
        """
        template_path = self._resolve_prompt_path(f"{self.name}.md")
        try:
            snapshot_prompt(self.config.sorta_root, self.name, template_path, self.config)
        except Exception as exc:
            log_warn(f"Prompt snapshot failed for {self.name}: {exc}")

    def _maybe_reorder(self, issue_ids: list) -> list:
        """Apply the priority card queue when ``PARALLEL_QUEUE_ENABLED`` is on.

        Falls back to the adapter's native ordering whenever the queue
        feature is disabled or the queue raises -- silent degradation
        means a queue bug never stops the runner.

        Reordering happens per paginated batch (size ``MAX_CARDS_<runner>``),
        not across the entire lane. If a higher-priority card is on a later
        page it still has to wait its turn — operators who need a global
        ordering should raise the per-runner ``MAX_CARDS_*`` setting.
        """
        if not issue_ids or len(issue_ids) < 2:
            return issue_ids
        if not getattr(self.config, "parallel_queue_enabled", False):
            return issue_ids
        try:
            queue = CardQueue(self.config, self.adapter)
            ordered = queue.build(list(issue_ids))
            if not ordered:
                return issue_ids
            return ordered
        except Exception as exc:  # noqa: BLE001 — silent degradation
            log_warn(f"CardQueue failed; using adapter order. ({exc})")
            return issue_ids

    def _resolve_work_dir(self, issue_key: str) -> str:
        """Resolve the target repo dir so Claude loads the target repo's
        ``CLAUDE.md`` / ``.claude`` / agents (not sorta.fit's own).

        Free in single-repo mode (``resolve_repo_for_card`` short-circuits
        to ``config.target_repo`` without an adapter call when the
        multi-repo registry is empty); routes per-card via the card's
        ``repo:`` label in multi-repo mode.
        """
        from sortafit.runner_lib import resolve_repo_for_card
        return resolve_repo_for_card(issue_key, self.adapter, self.config)

    def _transition(self, issue_key: str, verb: str) -> None:
        """Transition a card to the runner's target status."""
        from sortafit.runner_lib import runner_transition
        runner_transition(issue_key, self.to_status, verb, self.config, self.adapter)

    def _emit_card_failed(self, issue_key: str) -> str:
        """Emit the ``card_processed`` failed event enriched with the failure
        category and detail, and append a human-readable record to
        ``.sorta/failures.log`` so operators can review *why* a card failed
        without opening the board.

        Returns the failure category (so the parallel dispatcher can thread it
        into its ``_DispatchOutcome``) and resets the per-card failure state.
        """
        from sortafit.events import log_failure

        category = self._last_failure_category
        detail = self._last_failure_detail
        event_kwargs: dict[str, str] = dict(
            runner_name=self.name, card_key=issue_key, outcome="failed",
        )
        if category:
            event_kwargs["failure_category"] = category
        if detail:
            event_kwargs["failure_detail"] = detail[:500]
        log_event("card_processed", self.config, **event_kwargs)
        if category or detail:
            log_failure(self.config, self.name, issue_key, category, detail)
        self._last_failure_category = ""
        self._last_failure_detail = ""
        return category

    def _fail_deterministic(self, issue_key: str, message: str) -> None:
        """Post an actionable, marker-tagged comment for a deterministic failure.

        A deterministic failure (missing Write/Edit permission, a setup command
        that fails, or the model stalling with no progress) will repeat
        identically on the next cycle. The appended
        ``DETERMINISTIC_BLOCK_MARKER`` lets a later cycle skip the card (see
        ``runner_lib.is_deterministically_blocked``) until a human replies with
        a ``---`` note. Honors dry-run.
        """
        from sortafit.runner_lib import DETERMINISTIC_BLOCK_MARKER
        if DETERMINISTIC_BLOCK_MARKER not in message:
            message = f"{message}\n\n({DETERMINISTIC_BLOCK_MARKER})"
        if self.config.dry_run:
            self._dry_run_log(issue_key, "add_comment", comment=message)
        else:
            self.adapter.add_comment(issue_key, message)

    def _candidate_repo_roots(self) -> set[str]:
        """All target repo roots this runner may create worktrees under.

        Single-repo mode yields just ``config.target_repo``; multi-repo adds
        every ``TARGET_REPOS`` path. Used to clean up empty ``.worktrees``
        bases after the run now that worktrees live under the target repo
        instead of under ``sorta_root``.
        """
        roots: set[str] = set()
        if self.config.target_repo:
            roots.add(self.config.target_repo)
        for path in (getattr(self.config, "target_repos", {}) or {}).values():
            roots.add(path)
        return roots

    def _check_dependencies(self, issue_key: str) -> bool:
        """Check if a card is blocked by dependencies. Returns True if blocked."""
        from sortafit.deps import check_dependencies
        return check_dependencies(issue_key, self.adapter, self.config)

    def _dry_run_log(self, card_key: str, action: str, **details: str) -> None:
        """Log a suppressed action to the dry-run report file."""
        from sortafit.runner_lib import dry_run_log
        dry_run_log(self.config, self.name, card_key, action, **details)

    def _is_gate_configured(self, checkpoint: str) -> bool:
        """Return True when ``approval_gates`` lists ``checkpoint`` for this runner."""
        gates = getattr(self.config, "approval_gates", None) or {}
        return checkpoint in (gates.get(self.name) or [])

    def _check_approval_gate(
        self,
        issue_key: str,
        checkpoint: str,
        context_url: str = "",
    ) -> str:
        """Evaluate the approval gate for ``checkpoint`` on this runner.

        Returns one of ``"approved"``, ``"rejected"``, ``"pending"``,
        ``"disabled"`` (gate not configured for this checkpoint — call
        sites should treat this the same as ``"approved"``).

        Fails closed: any unexpected error is logged and returns
        ``"pending"`` so the runner re-tries on the next cycle rather
        than silently bypassing a configured human checkpoint. The
        operator notices the persistent skip + warning and can fix the
        underlying bug without an unapproved PR / merge slipping
        through.
        """
        try:
            from sortafit.approval_gate import check_gate
            return check_gate(
                self.config, self.adapter,
                runner_name=self.name,
                card_key=issue_key,
                checkpoint=checkpoint,
                context_url=context_url,
            )
        except Exception as exc:  # noqa: BLE001 — failure-tolerant boundary
            log_warn(f"Approval gate check failed for {issue_key}/{checkpoint}: {exc}")
            return "pending"

    def _begin_card(self, issue_key: str) -> None:
        """Reset this thread's per-card pickup state (called per card)."""
        self._pickup_tls.key = issue_key
        self._pickup_tls.notified = False

    def _mark_card_started(self, issue_key: str | None = None) -> None:
        """Announce that real work started on the current card -- once per card.

        ``card_picked_up`` used to fire before ``process_card``, so cards that
        were only *skipped* (approval pending, PR not approved, blocked by a
        dependency or a deterministic failure) posted to Slack/Teams every
        cycle. Now it fires when the card is actually worked: when Claude
        starts (``_render_and_run_claude``), or -- for runners that don't run
        Claude -- after ``process_card`` returns anything but ``"skipped"``
        (or raises). Runners may call this themselves as soon as they commit
        to working a card (e.g. before a Claude run that bypasses
        ``_render_and_run_claude``). Thread-local, so parallel workers each
        track their own card.
        """
        current = getattr(self._pickup_tls, "key", None)
        key = issue_key or current
        if not key:
            return
        if key != current:
            self._begin_card(key)
        if getattr(self._pickup_tls, "notified", False):
            return
        self._pickup_tls.notified = True
        self._notify_card_picked_up(key)

    def _notify_card_picked_up(self, issue_key: str) -> None:
        """Best-effort chat notification when a card is picked up.

        Called through ``_mark_card_started`` (once per worked card).

        Fires when any chat backend is configured (Slack or Microsoft
        Teams). The ``notify`` dispatcher itself short-circuits per
        backend when its webhook URL is unset, so this guard only avoids
        the cost of an adapter ``get_card_title`` call when nothing is
        configured at all.
        """
        if not (self.config.slack_webhook_url or self.config.teams_webhook_url):
            return
        title = ""
        try:
            title = self.adapter.get_card_title(issue_key)
        except Exception:
            pass
        try:
            from sortafit.notifications import notify
            notify(
                self.config, "card_picked_up",
                card_key=issue_key, card_title=title or "",
                runner_name=self.name,
            )
        except Exception:
            pass

    def _notify_runner_error(self, issue_key: str, exc: BaseException) -> None:
        """Best-effort chat notification when a card processing raises.

        Fires when any chat backend is configured (Slack or Microsoft
        Teams). The ``notify`` dispatcher itself short-circuits per
        backend when its webhook URL is unset.
        """
        if not (self.config.slack_webhook_url or self.config.teams_webhook_url):
            return
        try:
            from sortafit.notifications import notify
            notify(
                self.config, "runner_error",
                runner_name=self.name,
                card_key=issue_key, card_title="",
                error=str(exc)[:500],
            )
        except Exception:
            pass

    def _timestamp(self) -> str:
        """Return current timestamp matching bash date '+%Y-%m-%d %H:%M'."""
        return datetime.now().strftime("%Y-%m-%d %H:%M")
