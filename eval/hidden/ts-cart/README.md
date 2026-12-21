# Hidden acceptance tests for the ts-cart fixture

Not part of the fixture; they must fail for every seeded defect D01-D06 and
pass on the correct code. The library under test is read from `TS_CART_ROOT`.
vitest must come from the library root's `node_modules` (a defect copy made by
`scripts/apply_defect.sh` symlinks it).

    eval/hidden/ts-cart/run.sh examples/fixtures/ts-cart
    eval/hidden/ts-cart/run.sh /tmp/ts-cart-defects/D03

Equivalent: `TS_CART_ROOT=<dir> <dir>/node_modules/.bin/vitest run --root eval/hidden/ts-cart`
