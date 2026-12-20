// Order lifecycle of the py-orders fixture as a Quint state machine.
// Checked by `hipson check --mode deep`: typecheck, run tests, random simulation of every `inv*`
// invariant (quint run) and, when a Java runtime is available, bounded model checking (quint verify).
module orders {
  type State = Draft | Submitted | Paid | Shipped | Delivered | Cancelled

  pure val ORDERS: Set[int] = 1.to(3)

  var state: int -> State
  var paid: int -> bool
  var lines: int -> int

  action init = all {
    state' = ORDERS.mapBy(_ => Draft),
    paid' = ORDERS.mapBy(_ => false),
    lines' = ORDERS.mapBy(_ => 0),
  }

  action addLine(o: int): bool = all {
    state.get(o) == Draft,
    lines.get(o) < 3,
    lines' = lines.set(o, lines.get(o) + 1),
    state' = state,
    paid' = paid,
  }

  action submit(o: int): bool = all {
    state.get(o) == Draft,
    lines.get(o) > 0,
    state' = state.set(o, Submitted),
    paid' = paid,
    lines' = lines,
  }

  action pay(o: int): bool = all {
    state.get(o) == Submitted,
    state' = state.set(o, Paid),
    paid' = paid.set(o, true),
    lines' = lines,
  }

  action ship(o: int): bool = all {
    state.get(o) == Paid,
    state' = state.set(o, Shipped),
    paid' = paid,
    lines' = lines,
  }

  action deliver(o: int): bool = all {
    state.get(o) == Shipped,
    state' = state.set(o, Delivered),
    paid' = paid,
    lines' = lines,
  }

  action cancel(o: int): bool = all {
    Set(Draft, Submitted, Paid).contains(state.get(o)),
    state' = state.set(o, Cancelled),
    paid' = paid,
    lines' = lines,
  }

  action step = {
    nondet o = ORDERS.oneOf()
    any { addLine(o), submit(o), pay(o), ship(o), deliver(o), cancel(o) }
  }

  // Safety: nothing leaves the warehouse unpaid.
  val invShippedWasPaid = ORDERS.forall(o => Set(Shipped, Delivered).contains(state.get(o)) implies paid.get(o))

  // Validation: every order past Draft (and not cancelled) has at least one line.
  val invSubmittedHasLines = ORDERS.forall(o =>
    not(Set(Draft, Cancelled).contains(state.get(o))) implies lines.get(o) > 0)

  run happyPathTest =
    init.then(addLine(1)).then(submit(1)).then(pay(1)).then(ship(1)).then(deliver(1))
      .expect(state.get(1) == Delivered and paid.get(1))

  run cancelAfterPaymentTest =
    init.then(addLine(2)).then(submit(2)).then(pay(2)).then(cancel(2))
      .expect(state.get(2) == Cancelled)
}
