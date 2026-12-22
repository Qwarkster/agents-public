//! Pure, deterministic domain logic for {{slug}}.
//!
//! Nothing here may touch the network, the filesystem, the clock or an
//! OS-provided random source: the server passes every input in, and the same
//! seed must always produce the same state.

/// A small deterministic generator (SplitMix64) for dice and other game rolls.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Rng {
    state: u64,
}

impl Rng {
    /// Creates a generator from a caller-supplied seed.
    pub const fn new(seed: u64) -> Self {
        Self { state: seed }
    }

    /// Returns the next 64-bit value.
    pub fn next_u64(&mut self) -> u64 {
        self.state = self.state.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.state;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    }

    /// Rolls one die with `sides` faces and returns a value in `1..=sides`.
    pub fn roll(&mut self, sides: u32) -> u32 {
        assert!(sides > 0, "a die needs at least one face");
        (self.next_u64() % u64::from(sides)) as u32 + 1
    }
}

#[cfg(test)]
mod tests {
    use super::Rng;

    #[test]
    fn same_seed_gives_the_same_sequence() {
        let mut a = Rng::new(42);
        let mut b = Rng::new(42);
        for _ in 0..16 {
            assert_eq!(a.next_u64(), b.next_u64());
        }
    }

    #[test]
    fn different_seeds_diverge() {
        assert_ne!(Rng::new(1).next_u64(), Rng::new(2).next_u64());
    }

    #[test]
    fn rolls_stay_within_the_die() {
        let mut rng = Rng::new(7);
        for _ in 0..1_000 {
            let roll = rng.roll(20);
            assert!((1..=20).contains(&roll), "roll out of range: {roll}");
        }
    }
}
