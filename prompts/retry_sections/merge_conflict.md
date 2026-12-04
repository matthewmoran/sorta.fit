The previous attempt could not be merged: the branch conflicts with the base branch (named in the "Previous attempt" commands above), and GitHub's automatic branch update could not resolve it. The implementation itself was not rejected — your job is to bring the branch up to date without losing either side's intent.

**Treat this as a merge, not a rewrite:**

1. **Bring in the base branch.** Fetch the base branch from origin and merge `origin/<base branch>` into this branch in the worktree. If the merge reports no conflicts, commit the merge and stop.
2. **Understand both sides before editing.** For each conflicted file, read the base-branch change (what landed while this card was in review) and this branch's change. Decide what the combined result must do; do not blindly pick "ours" or "theirs".
3. **Resolve every conflict hunk and remove every marker.** No `<<<<<<<`, `=======`, or `>>>>>>>` lines may remain anywhere. Check with `git diff --check` and a search for the markers before committing.
4. **Re-run the tests.** The base branch may have changed APIs this card depends on. Fix only what the merge broke; do not refactor.
5. **Commit the merge** with a message like `merge <base branch> and resolve conflicts`. Do not push — the runner pushes after its checks.
6. **Keep the card's scope.** The review feedback section above, if any, still applies; do not add features or unrelated fixes while resolving.

If a conflict cannot be resolved without a product decision (both sides changed the same behavior in incompatible ways), keep the branch's version, note the conflict and the question under "Could not resolve" in your output summary, and finish the rest.
