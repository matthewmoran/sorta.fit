The previous attempt was rejected for style, naming, or code quality issues — the code works correctly but doesn't meet the project's conventions or readability standards.

**This category is mechanical but requires discipline:**

1. **Run the formatter first.** If the project has one (`black`, `prettier`, `rustfmt`, etc.), run it before you change anything else. Many style issues disappear automatically.
2. **Run the linter.** Fix every warning the linter flags, not just the ones the reviewer mentioned. A clean linter output is the minimum bar.
3. **Match the surrounding code.** For naming, indentation, comment style, import order — look at the neighboring files and match their conventions. Do not introduce a new style even if it's "objectively better."
4. **Remove dead code.** If the reviewer flagged unused imports, unused variables, or dead branches, check the entire file for similar issues, not just the flagged lines.
5. **Do not make behavioral changes.** Style fixes should not change what the code does. If you find yourself refactoring logic in a "style" retry, stop — you are out of scope.
6. **Re-run the tests after style changes.** Style changes should never break tests. If they do, you accidentally changed behavior.

Style retries are often tempting to rush because they feel trivial. Don't — a rushed style retry that changes behavior or misses lint warnings will bounce again.
