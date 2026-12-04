The previous attempt had syntax or compilation errors — the code cannot even be parsed or compiled, let alone run.

**This category is the most mechanical and the most urgent:**

1. **Find every syntax/compile error first.** Run the language's parser/compiler (e.g., `python -m py_compile <files>`, `tsc --noEmit`, `cargo check`). Collect the full list of errors before fixing any.
2. **Fix the errors one file at a time.** Re-run the parser/compiler after each file and confirm it's clean before moving on.
3. **Do not introduce new errors.** If your fix for one error creates another, stop and reconsider — you might be on the wrong track.
4. **Check imports and dependencies.** Many syntax errors are actually missing imports, unresolved names, or circular imports. Resolve those before touching logic.
5. **After the code compiles, run the tests.** A compiling codebase can still be wrong — syntax correctness is the floor, not the ceiling.

If a syntax error is caused by incomplete work (e.g., a half-written function), either complete it per the spec or revert that change entirely — do not leave a stub that compiles but does nothing.
