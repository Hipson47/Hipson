# quint-orders: a small formal model with seeded defects

`orders.qnt` models the order lifecycle of the `py-orders` fixture (Draft → Submitted → Paid → Shipped →
Delivered, with Cancel from Draft/Submitted/Paid) for three orders at once.

| Name | What it states |
|---|---|
| `invShippedWasPaid` | nothing is shipped or delivered unless it was paid |
| `invSubmittedHasLines` | every order past Draft (and not cancelled) has at least one line |
| `happyPathTest`, `cancelAfterPaymentTest` | two concrete runs (`quint test`) |

Seeded defects (`git apply defects/DNN.patch`):

| Defect | Class | Caught by |
|---|---|---|
| `D01` | invalid state transition: an order can ship before it is paid | `quint run --invariant invShippedWasPaid` |
| `D02` | missing validation: an order can be submitted without lines | `quint run --invariant invSubmittedHasLines` |

Both concrete run tests still pass with either defect applied: the example runs never take the bad path.

## What the checks guarantee

- `quint typecheck`: the model is well formed. Nothing about behaviour.
- `quint test`: the named runs behave as written. Example-based.
- `quint run` (what `hipson check` uses in standard and deep mode): **random simulation** of a fixed number
  of traces (`--max-samples`, `--max-steps`, fixed `--seed`). A violation is a real counterexample; "no
  violation" is evidence, not proof.
- `quint verify` (deep mode, only with a Java 17+ runtime for Apalache): **bounded model checking** of every
  execution up to `--max-steps`. Still bounded: nothing is claimed beyond that depth. Without Java the check is
  reported as `unavailable`, never as passed.

The model is hand-written next to the code: it checks the design, not the Python implementation. Keeping the
two in step is a review task.

```
quint typecheck orders.qnt
quint test orders.qnt
quint run orders.qnt --invariant invShippedWasPaid --max-samples 2000 --max-steps 20 --seed 0x2a
hipson check --mode deep        # from this directory, in a git repository
```
