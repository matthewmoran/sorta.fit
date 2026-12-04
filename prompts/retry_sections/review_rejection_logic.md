The previous attempt had logic bugs — the code runs but does the wrong thing. This is the highest-risk category because the code "works" superficially, making it easy to ship another broken version.

**Slow down before writing code:**

1. **Re-read the original specification.** Do not skim. Read every acceptance criterion, every example, every edge case mentioned. Before coding, you should be able to describe in one sentence what the feature is supposed to do.
2. **Enumerate edge cases in writing.** Before changing code, list every edge case the reviewer mentioned AND every edge case you can think of yourself: empty inputs, zero/negative values, null/None, concurrent access, unicode, very large inputs, boundary values, off-by-one scenarios. Treat the reviewer's feedback as a starting point, not a complete list.
3. **Walk through each case in the code mentally.** For each edge case in your list, trace through the current code and ask: what does this return? Is that right? If you cannot answer confidently without running the code, you don't understand it well enough.
4. **Write or update tests for the edge cases FIRST.** A test that captures the correct behavior for the edge case, then fix the code until the test passes. Do not write the fix before the test — that way lies "I changed it and it looks right" reasoning.
5. **Check for related bugs.** Logic errors often travel in pairs. If the reviewer found one off-by-one, check every similar boundary in the same module. If they found one missing null check, check every other place where the same variable is used.
6. **Do not guess at intent.** If the spec is ambiguous about what the correct behavior should be in an edge case, do not assume — list the question under "Could not resolve" in your output summary so a human can answer it.
