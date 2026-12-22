# Working rules

- Read the README and the code you touch first. Documented behaviour outside the task must keep working.
- Before you finish, run the whole verification: `uv run pytest`, `uv run ruff check .` and `uv run mypy`.
- Add tests for the behaviour you add, and for documented behaviour your change could affect. Cover edge cases, not
  only the happy path. For a rule that must hold for all inputs, prefer a property test if Hypothesis is available.
- Never weaken, skip or delete a test, an assertion or a check to get a pass.
- If a check fails for a reason that is not your change, do not fix it. Say so in your final message.
- In the final message, state what you verified and what you did not.
