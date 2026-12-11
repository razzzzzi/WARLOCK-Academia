# Maker risk and pricing

Facts in this file were checked against `maker/src/config.rs`, `maker/src/pricing.rs`, `maker/src/risk.rs`, `maker/src/pow.rs` and `maker/src/sponsor.rs` in the `parnote` repository.

## Contents

1. Price model
2. Reference feed
3. Reserve-ratio policy
4. Signed quotes and tolerance
5. Fee reserve and SOL floors
6. Risk caps
7. Confirmation tiers
8. Anti-griefing
9. Fee spending
10. Sponsorship limits
11. Tuning rules

## 1. Price model

- Prices are whole units of the asset per 1 SOL, scaled by `1e8` (`mid_price_e8`, `bid_e8`, `ask_e8`).
- The maker applies `half_spread_bps` on each side of the reference mid, then snaps bid and ask outward to a `50` bps tick grid.
- The snapped total spread stays within `500` bps. That is why the effective half-spread is capped at `190` bps (`MAX_EFFECTIVE_HALF_SPREAD_BPS`).
- Each served asset has its own reference feed, inventory and hot floor (`assets`). An empty `assets` list means `zephyr:ZPH` only.
- All amounts are integers. Lamports for SOL, atomic units (12 decimals) for Zephyr assets.

## 2. Reference feed

The maker reads `mid_price_e8` from `reference_feed_url`, or from the per-asset `reference_feed_url` in `assets`.

| Rule | Value |
| :--- | :--- |
| Maximum feed age | `max_feed_age_s`, ceiling `60` s. Older means `PRICE_STALE` |
| Sanity band | `min_reference_price_e8` to `max_reference_price_e8`, per asset when set |
| Single-sample jump cap | `max_feed_jump_bps`, default `1000` (10%) |
| Regime-shift ceiling | `max_regime_shift_bps`, default `2500` (25%) |
| Pricing record age | `max_pr_age_secs`, default `300` |
| Signed fields | `asset`, `mid_price_e8`, `reserve_ratio_bps`, `updated_at_utc`, `pr_timestamp`, `pr_height` |
| Signature domain | `parnote-reference-feed-v1` |

Jump handling:

- A sample within the jump cap of the last accepted price is accepted.
- A sample over the cap is rejected and becomes a pending candidate.
- The candidate is accepted only after `3` consecutive samples that lie within `200` bps of it.
- One or two outliers never move the price. A noisy or oscillating feed never confirms.

A cleartext `http` feed is allowed only from a loopback host or when `reference_feed_signing_pubkey_hex` is set.

## 3. Reserve-ratio policy

`reserve_ratio_policy` is optional. It reacts to the Zephyr reserve ratio reported by the feed, in basis points (`40000` means 400%).

| Field | Effect |
| :--- | :--- |
| `assets` | Covered assets. Default `zephyr:ZSD`, `zephyr:ZRS`, `zephyr:ZYS` |
| `widen_below_bps` | Below this ratio the half-spread grows by `extra_half_spread_bps` and quotes carry `asset_status` `RESERVE_RATIO_WIDENED` |
| `pause_below_bps` | Below this ratio, or when the ratio is unknown, quotes and new swaps of the covered assets answer `503` `PAUSED` |

Constraints: `0 < widen_below_bps`, and `pause_below_bps <= widen_below_bps`. Open swaps always continue.

## 4. Signed quotes and tolerance

- `GET /quote` returns a `signed_quote` signed with the maker key over the domain `parnote-maker-quote-v1`. Its `quote_id` equals the proof-of-work nonce.
- The quote and its challenge expire together after `pow_challenge_ttl_s` (`1` to `120` s).
- At `POST /swap/init`, a taker that echoes a valid `signed_quote` gets an adverse-drift tolerance of `quote_tolerance_bps`. That value may not exceed `half_spread_bps`, so a taker can never cross the mid.
- Without a verified signed quote the tolerance is `0` bps.
- A quote more than `200` bps away on the favorable side is also refused with `PRICE_STALE`, so stale quotes refresh after a large move.
- Proof of work: `SHA256("parnote-pow-v1" || maker_key || nonce || request_hash || solution)` with at least `pow_bits` leading zero bits. The Tor listener adds `pow_bits_tor`. Each nonce is single use.

## 5. Fee reserve and SOL floors

The maker must always be able to pay for claims, refunds and settles of its open swaps.

```text
required_fee_reserve = open_swaps * (urgent_fee_max_lamports + settle_cost_reserve_lamports)
free_sol             = sol_available - sol_reserved
healthy              = free_sol >= required_fee_reserve
```

| Key | Role |
| :--- | :--- |
| `min_sol_reserve_lamports` | SOL floor that sponsorship and quoting may not drain. Default `100000000` (0.1 SOL) |
| `sol_hot_floor_lamports` | Hot-wallet SOL floor |
| `urgent_fee_max_lamports` | Per-swap urgent fee reserve. `50000000` lamports (0.05 SOL) in the development default config |
| `settle_cost_reserve_lamports` | Per-swap settle cost reserve |

A new swap is refused with `CAPACITY_EXHAUSTED` when, after the swap, free SOL would fall below:

```text
required_fee_reserve(open_swaps + 1) + max(sol_hot_floor_lamports, min_sol_reserve_lamports)
```

For a `zph_to_sol` swap the maker's own SOL outflow counts too: payout, deployer fee, `claim_stipend_lamports` and a state rent buffer of `4000000` lamports.

When the live balance falls below the reserve for open swaps, the daemon engages an automatic intake pause. It clears itself when the reserve recovers. The status field is `fee_reserve_healthy`.

## 6. Risk caps

| Key | Limits | Refusal |
| :--- | :--- | :--- |
| `min_payout_lamports`, `max_payout_lamports` | Payout range of one swap | `INVALID_REQUEST` |
| `max_open_swaps` | Simultaneous open swaps | `CAPACITY_EXHAUSTED` |
| `exposure_cap_lamports` | Total payout of `zph_to_sol` swaps settled with fewer than 60 confirmations. Ceiling 15 SOL | `CAPACITY_EXHAUSTED` |
| `max_locked_sol_lamports` | SOL locked at once in `zph_to_sol` swaps | `CAPACITY_EXHAUSTED` |
| `daily_notional_cap_lamports` | Daily notional per direction | `CAPACITY_EXHAUSTED` |
| `zph_hot_floor_atomic`, per-asset `hot_floor_atomic` | Asset balance that must remain after a `sol_to_zph` swap | `CAPACITY_EXHAUSTED` |
| `max_balance_staleness_secs` | Age of the last asset balance poll before quoting halts. Default `60` | quoting halts |
| `max_pending_negotiations`, `max_pending_per_bucket` | Unconfirmed negotiations | `CAPACITY_EXHAUSTED` |

A `sol_to_zph` swap fails closed when the unlocked asset balance has not been observed yet.

Intake stops with `PAUSED` when any of these holds: kill switch, automatic pause, target chain paused or unsynchronized, dual-daemon divergence.

## 7. Confirmation tiers

`conf_tiers` maps a payout ceiling to a required target-chain confirmation count. The first tier whose `max_payout_lamports` covers the payout applies. The result is never below the protocol floor for that payout. A swap needing fewer than 60 confirmations counts toward `exposure_cap_lamports`.

## 8. Anti-griefing

Each taker identity accrues strikes. A strike sets a cooldown of `60 s * 2^strikes`, capped at `3600` s. During a cooldown the identity gets `429` `RATE_LIMITED` with a retry time.

| Event | Strikes |
| :--- | :--- |
| Abandoned negotiation, never opened, invalid proof of knowledge | 1 |
| Taker lock stalled unmined for 15 minutes | 2 |
| Taker as Bob never locked | 3 |

## 9. Fee spending

- `daily_fee_budget_lamports` bounds non-urgent fee spending per day.
- A retry that carries a revealed secret (`claim` or `refund` after the secret was broadcast) always bypasses the daily budget. Never try to block it.
- The urgent priority fee is bounded by 2% of the payout and a hard cap of 0.05 SOL.

## 10. Sponsorship limits

`POST /swap/sponsor` lets the maker pay rent atomically for a shielded funding. It fails closed with `SPONSOR_UNAVAILABLE` unless `jito_bundle_url` and `sponsor_vk_path` are configured.

| Limit | Value |
| :--- | :--- |
| `sponsor_max_global_rent_lamports` | Outstanding sponsored rent, all requesters |
| `sponsor_max_per_requester_rent_lamports` | Outstanding sponsored rent, one requester |
| Lease lifetime | `120` s |
| Active leases per requester | `2` |
| Priority fee per sponsored transaction | at most `10000000` lamports |

## 11. Tuning rules

1. Change one parameter at a time and run `--validate-only`.
2. Never set `quote_tolerance_bps` above `half_spread_bps`. Validation refuses it.
3. Never raise `max_feed_age_s`, `max_feed_jump_bps` or the price band to keep quoting through a feed problem. Fix the feed.
4. Raise a cap only together with the balances that back it. A larger `max_open_swaps` needs a larger SOL reserve by the formula in section 5.
5. Lowering `conf_tiers` confirmations raises reorg exposure. It cannot go below the protocol floor.
6. Wider `half_spread_bps` reduces adverse selection and reduces fills. State both effects to the operator.
