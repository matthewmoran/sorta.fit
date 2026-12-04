The previous attempt had failing tests. This category is about **test correctness** — either tests you wrote don't pass, or tests that previously passed now fail because of your changes.

**Work test-first on this retry:**

1. **Reproduce the failures before fixing anything.** Run the test suite and capture the failing output. Read each failure message carefully — the error text tells you what's wrong.
2. **Do not modify tests to make them pass.** If a test is genuinely wrong (e.g., encodes a stale requirement), explain why under "Could not resolve" in your output summary and leave the decision to a human — do not silently rewrite the test.
3. **Fix the production code, then re-run tests.** After each fix, run the relevant test(s) again and confirm they pass. Do not move to the next item until the current one is green.
4. **Run the full suite at the end.** Even if individual tests pass, a final full-suite run is required to catch regressions your fix might have introduced.
5. **Do not commit until every test passes.** No exceptions.

If you cannot get a test to pass despite reasonable effort, leave the branch in a state where the failing test is clearly marked (do not skip it, do not delete it) and describe what you tried under "Could not resolve" in your output summary.
