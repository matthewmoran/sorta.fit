The previous attempt timed out — either Claude ran too long or the work didn't complete before the runtime limit. This category signals that the task as scoped may be too large for a single pass.

**Approach this retry as a scoping problem, not just a speed problem:**

1. **Review what the previous attempt accomplished.** Check the branch for any commits. If there's partial work, you do NOT need to redo it — continue from where it left off.
2. **Identify the biggest remaining piece of work.** Pick one concrete, completable unit. Not the whole card — just the next meaningful step.
3. **Do that one piece completely.** Write the code, run the tests, commit. Then stop.
4. **Describe what remains in your output summary.** If the full card can't be finished in one retry, say so explicitly under "Could not resolve" so the next pass (or a human) can pick it up. Do not silently ship partial work without flagging it.
5. **Keep edits narrow.** Do not touch files that aren't directly required for this step. Broad refactors eat time and make timeouts more likely.
6. **Watch for infinite loops or expensive operations.** The previous timeout may have been caused by code that doesn't terminate (e.g., a while loop without a break, a network call without a timeout, an unbounded recursion). If the previous commits contain code like this, fix it early in the retry.

A retry that ships a small, complete, tested piece is always better than a retry that tries to finish everything and times out again.
