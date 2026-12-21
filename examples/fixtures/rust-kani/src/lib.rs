pub mod ring {
    /// A fixed-capacity FIFO queue. A zero-capacity queue is always full.
    pub struct Ring<const N: usize> {
        slots: [u32; N],
        head: usize,
        len: usize,
    }

    impl<const N: usize> Ring<N> {
        pub fn new() -> Self {
            Self {
                slots: [0; N],
                head: 0,
                len: 0,
            }
        }

        /// Returns the original value if the queue is full.
        pub fn push(&mut self, value: u32) -> Result<(), u32> {
            if self.is_full() {
                return Err(value);
            }

            let tail = self.head + self.len;
            let tail = if tail < N { tail } else { tail - N };
            self.slots[tail] = value;
            self.len += 1;
            Ok(())
        }

        pub fn pop(&mut self) -> Option<u32> {
            if self.len == 0 {
                return None;
            }

            let value = self.slots[self.head];
            self.head = (self.head + 1) % N;
            self.len -= 1;
            Some(value)
        }

        pub fn len(&self) -> usize {
            self.len
        }

        pub fn is_full(&self) -> bool {
            self.len == N
        }
    }
}

pub mod math {
    /// Returns the midpoint, rounded toward the lower endpoint.
    pub fn midpoint(a: u32, b: u32) -> u32 {
        a.min(b) + a.abs_diff(b) / 2
    }

    /// Returns the sum of line-item totals, or None on a mismatch or overflow.
    pub fn checked_total(prices: &[u32], qty: &[u32]) -> Option<u32> {
        if prices.len() != qty.len() {
            return None;
        }

        let mut total = 0_u32;
        for (&price, &quantity) in prices.iter().zip(qty) {
            let line = u64::from(price) * u64::from(quantity);
            total = total.checked_add(u32::try_from(line).ok()?)?;
        }
        Some(total)
    }
}

#[cfg(test)]
mod tests {
    use super::{math, ring::Ring};

    #[test]
    fn ring_pops_in_insertion_order() {
        let mut ring = Ring::<4>::new();
        assert_eq!(ring.pop(), None);
        assert_eq!(ring.push(10), Ok(()));
        assert_eq!(ring.push(20), Ok(()));
        assert_eq!(ring.len(), 2);
        assert_eq!(ring.pop(), Some(10));
        assert_eq!(ring.pop(), Some(20));
        assert_eq!(ring.pop(), None);
    }

    #[test]
    fn full_ring_rejects_an_extra_value() {
        let mut ring = Ring::<2>::new();
        assert_eq!(ring.push(1), Ok(()));
        assert_eq!(ring.push(2), Ok(()));
        assert!(ring.is_full());
        assert_eq!(ring.push(3), Err(3));
        assert_eq!(ring.pop(), Some(1));
        assert!(!ring.is_full());
    }

    #[test]
    fn midpoint_rounds_down_for_either_argument_order() {
        assert_eq!(math::midpoint(8, 3), 5);
        assert_eq!(math::midpoint(3, 8), 5);
    }

    #[test]
    fn total_sums_line_items() {
        assert_eq!(math::checked_total(&[5, 12], &[3, 2]), Some(39));
    }

    #[test]
    fn total_rejects_mismatched_lists() {
        assert_eq!(math::checked_total(&[5, 12], &[3]), None);
    }
}

#[cfg(kani)]
mod proofs {
    use super::{math, ring::Ring};

    #[kani::proof]
    fn midpoint_stays_between_endpoints() {
        let a: u32 = kani::any();
        let b: u32 = kani::any();
        let middle = math::midpoint(a, b);

        assert!((a.min(b)..=a.max(b)).contains(&middle), "midpoint in range");
    }

    #[kani::proof]
    #[kani::unwind(4)]
    fn checked_total_matches_u64_sum() {
        const MAX_ITEMS: usize = 3;
        let prices: [u32; MAX_ITEMS] = kani::any();
        let qty: [u32; MAX_ITEMS] = kani::any();
        let prices_len: usize = kani::any();
        let qty_len: usize = kani::any();
        kani::assume(prices_len <= MAX_ITEMS && qty_len <= MAX_ITEMS);

        let actual = math::checked_total(&prices[..prices_len], &qty[..qty_len]);

        if prices_len != qty_len {
            assert_eq!(actual, None, "mismatched lengths are rejected");
            return;
        }

        let mut sum = 0_u64;
        for i in 0..prices_len {
            // Saturation only occurs when the sum is already too large for u32.
            sum = sum.saturating_add(u64::from(prices[i]) * u64::from(qty[i]));
        }

        assert_eq!(actual, u32::try_from(sum).ok(), "total matches u64 sum");
    }

    #[kani::proof]
    #[kani::unwind(7)]
    fn ring_preserves_capacity_and_fifo() {
        const CAPACITY: usize = 4;
        const MAX_STEPS: usize = 6;
        let mut ring = Ring::<CAPACITY>::new();

        // The reference queue appends without wrapping and advances on each pop.
        let mut accepted = [0; MAX_STEPS];
        let mut pushed = 0;
        let mut popped = 0;
        let steps: usize = kani::any();
        kani::assume(steps <= MAX_STEPS);

        for _ in 0..steps {
            if kani::any() {
                let value: u32 = kani::any();
                if pushed - popped == CAPACITY {
                    assert_eq!(ring.push(value), Err(value), "full ring rejects pushes");
                } else {
                    assert_eq!(ring.push(value), Ok(()), "ring accepts pushes with space");
                    accepted[pushed] = value;
                    pushed += 1;
                }
            } else if popped == pushed {
                assert_eq!(ring.pop(), None, "empty ring returns None");
            } else {
                assert_eq!(ring.pop(), Some(accepted[popped]), "pop returns FIFO value");
                popped += 1;
            }

            assert!(ring.len() <= CAPACITY, "ring length is within capacity");
            assert_eq!(ring.len(), pushed - popped, "ring length matches model");
            assert_eq!(ring.is_full(), pushed - popped == CAPACITY);
        }

        // Check the remaining values even if the last generated operation pushed.
        for &value in &accepted[popped..pushed] {
            assert_eq!(ring.pop(), Some(value), "drain returns FIFO value");
        }
        assert_eq!(ring.pop(), None, "ring is empty after drain");
    }
}
