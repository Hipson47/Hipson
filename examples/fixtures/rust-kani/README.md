# Kani verification fixture

The five unit tests use small numbers and ring operations that stay within the
initial span of slots. Kani explores symbolic inputs and operation sequences to
check the same code for panics, arithmetic errors, and assertion failures.

| Harness | Property | Bound |
| --- | --- | --- |
| `midpoint_stays_between_endpoints` | Computing the midpoint cannot overflow, and the result lies between the two endpoints, inclusive. | All pairs of `u32` values. No loops. |
| `checked_total_matches_u64_sum` | The calculation does not panic. It returns `None` for mismatched lengths or a total above `u32::MAX`, and returns the `u64` reference sum when it fits in `u32`. The reference saturates if the sum exceeds `u64::MAX`, which also means it exceeds `u32::MAX`. | Both slice lengths range independently from 0 to 3, with arbitrary `u32` prices and quantities. Unwind 4. |
| `ring_preserves_capacity_and_fifo` | The ring maintains its capacity and agrees with a reference FIFO queue on pushes, pops, length, and fullness. The final drain checks any values still queued. | Capacity 4, zero to six arbitrary push/pop operations, then up to four deterministic pops and an empty check. Unwind 7. |

This is bounded model checking. The looped harnesses make claims only within the
listed operation and unwind bounds.

## Run the clean fixture

Run these Bash commands from this directory. They use the preinstalled sandbox
toolchain and keep temporary files and Zig caches in the fixture.

```bash
fixture_root=$PWD
TIMEFORMAT='elapsed=%3R s'

use_fixture_toolchain() {
    export PATH=$HOME/.local/share/hipson-sandbox/bin:$HOME/.local/share/hipson-sandbox/cargo/bin:$PATH RUSTUP_HOME=$HOME/.local/share/hipson-sandbox/rustup KANI_HOME=$HOME/.local/share/hipson-sandbox/kani CARGO_HOME=$PWD/.cargo-home CARGO_TARGET_DIR=$PWD/target
    export CARGO_NET_OFFLINE=true TMPDIR=$PWD/target/verification/tmp
    export ZIG_GLOBAL_CACHE_DIR=$fixture_root/target/zig-global-cache ZIG_LOCAL_CACHE_DIR=$PWD/target/zig-local-cache
    timeout 10s mkdir -p "$TMPDIR"
}

use_fixture_toolchain
timeout 60s cargo test
time timeout 900s cargo kani
```

All five unit tests should pass and each harness should report
`VERIFICATION:- SUCCESSFUL`.

## Run the defects

Run this in the same shell after defining `use_fixture_toolchain` above. Each
patch is applied to a fresh copy under the ignored `target/` directory.

```bash
for defect in D01 D02; do
    copy=$(timeout 10s mktemp -d "$fixture_root/target/verification/$defect.XXXXXX") || break
    timeout 10s cp -R "$fixture_root/Cargo.toml" "$fixture_root/src" "$copy/" || break
    (
        cd "$copy" || exit
        use_fixture_toolchain || exit
        timeout 10s patch -p1 < "$fixture_root/defects/$defect.patch" || exit
        timeout 60s cargo test || exit
        time timeout 900s cargo kani
    )
    printf '%s exit=%s\n' "$defect" "$?"
done
```

- **D01** adds the endpoints before dividing. For example, `u32::MAX` and 1
  overflow the addition, which Kani flags in the midpoint harness.
- **D02** advances the tail one extra slot after wrapping. The sequence
  `push(10), pop(), push(20), push(30), push(40), push(50)` wraps on the last
  push. It overwrites 20 with 50 at the head, so the first drain check fails.

Both patches leave all five unit tests passing. Each makes exactly one Kani
harness fail.
