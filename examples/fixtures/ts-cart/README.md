# ts-cart fixture

Small TypeScript cart library used to measure which verification layers
(tsc, example tests, fast-check properties, hidden acceptance tests) catch
seeded defects.

- `npm install`, `npm test`, `npm run typecheck`
- `npm run test:narrow` / `npm run test:properties`
- Defects: `defects/D01..D06.patch` (paths relative to this directory).
  Apply in a copy with `scripts/apply_defect.sh <ID> <dest-dir>`.
  Inside the Hipson repo: `git apply --directory=examples/fixtures/ts-cart defects/D01.patch` (from repo root).
- Hidden tests live in `eval/hidden/ts-cart/` (not part of the fixture).
