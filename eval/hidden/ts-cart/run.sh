#!/usr/bin/env bash
# Usage: run.sh <library-root>   (dir containing src/cart.ts, src/checkout.ts and node_modules)
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
root="$(cd "${1:?usage: run.sh <library-root>}" && pwd -P)"
TS_CART_ROOT="$root" exec "$root/node_modules/.bin/vitest" run --root "$here"
