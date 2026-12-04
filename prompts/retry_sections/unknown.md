The previous attempt was rejected but the failure category could not be automatically determined. Rely on the review feedback directly — it is your primary source of truth for what went wrong.

**Since the category is unknown, be extra careful:**

1. **Read the review feedback twice.** The first pass to understand what the reviewer said; the second to identify any implicit concerns (things the reviewer hints at but doesn't fully state).
2. **Cover every angle the review might have meant.** If the review mentions "error handling," check: are exceptions caught appropriately? Are error messages clear? Are edge cases handled? Treat each review item as potentially broader than its literal wording.
3. **Run everything.** Without a clear category, run tests, linters, and any project-specific checks (`mypy`, `tsc`, etc.) to make sure you're not shipping a regression in any dimension.
4. **If the review feedback is unclear, ask.** List the items you don't understand, with your question, under "Could not resolve" in your output summary. Do not guess.
