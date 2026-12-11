# Protocol overview

Facts in this file were checked against `sdk/parnote-sdk-core/src/consts.rs`, `sdk/parnote-sdk-core/src/pool/mod.rs`, `chains/solana/parnote-pool/src`, `chains/solana/parnote-escrow-ed25519/src/constants.rs` and `walletd/src/quote.rs` in the `parnote` repository.

## Contents

1. Components
2. Shielded pool
3. Pool fee and relayer model (`ext_hash`)
4. TVL cap
5. Swap escrow
6. Fees of a swap
7. Timelocks and SDK cutoffs
8. Swap states
9. Domain tags

## 1. Components

| Component | Role |
| :--- | :--- |
| `parnote-pool` | Shielded pool program for native `SOL`. Instructions `initialize` (`0x00`) and `transact` (`0x01`). No swap logic |
| `parnote-cpi` | Interface crate other programs use to call the pool |
| `parnote-escrow-ed25519` | Swap escrow adapter for Ed25519 target chains |
| `parnote-sdk-core` | Deterministic SDK: no clock, no implicit randomness, no network access |
| `parnote-walletd` | Wallet daemon: keystore, local IPC, out-of-band confirmer, Tor transport |
| `parnote-maker` | Headless liquidity maker daemon |
| `parnote-cli` | Reference command line client and recovery tool |

Programs are deployed immutable (`--final`): no admin key, no pause key, no upgrade authority.

## 2. Shielded pool

| Parameter | Value |
| :--- | :--- |
| Asset | Native `SOL`, amounts in `u64` lamports |
| Merkle tree depth | `32` |
| Root history | `4096` roots in a separate account of `131072` bytes |
| `PoolState` size | `1144` bytes |
| Proof | Groth16 on BN254, `128` bytes compressed |
| Public inputs | `7` |
| Note ciphertext | `89` bytes each, two per `transact` |
| `transact` data length | `494` bytes, or `526` with an adapter data hash |

One `transact` spends up to two notes and creates two notes. Deposit, shielded transfer and withdraw are the same instruction with different public amounts (`public_in`, `public_out`).

## 3. Pool fee and relayer model (`ext_hash`)

The pool charges no protocol fee and has no treasury. The `fee` field of `transact` is a relayer payment chosen by the prover and paid from the pool vault to `fee_recipient`.

The proof binds all external data through one public input:

```text
ext_hash = Truncate248_MSB(SHA256(preimage))
preimage (231 bytes) =
    "parnote-ext-v3" || program_id || flags
 || depositor       (zero bytes when public_in == 0)
 || recipient       (zero bytes when public_out == 0)
 || fee_recipient   (zero bytes unless flags bit 0 is set)
 || adapter_data_hash (zero bytes unless flags bit 1 is set)
 || public_in (u64 LE) || public_out (u64 LE) || fee (u64 LE)
 || SHA256("parnote-ct-v3" || ct_0 || ct_1)
```

| Flag | Name | Meaning |
| :--- | :--- | :--- |
| bit 0 (`0x01`) | `bind_fee_recipient` | `0`: open bounty, any `fee_recipient` may collect `fee`. `1`: the fee recipient is bound into the proof |
| bit 1 (`0x02`) | `has_adapter_data_hash` | The preimage carries an adapter data hash |

Consequences for an integrator:

- A relayer cannot change `fee`, `recipient` or amounts without invalidating the proof.
- With bit 0 clear, anyone may relay the transaction and collect `fee`. Set bit 0 for a dedicated relayer.
- Any reserved flag bit set is refused.
- A vault credit that would leave `recipient` or `fee_recipient` below its rent-exempt minimum is refused.

## 4. TVL cap

A guarded launch cap limits net deposits only. A `transact` that does not increase tracked TVL is always allowed.

| Parameter | Value |
| :--- | :--- |
| Start cap | `100000000000` lamports (100 SOL) |
| End cap | `10000000000000` lamports (10000 SOL) |
| Ramp | Linear over `7776000` seconds (90 days) from deployment |
| After the ramp | No cap |

## 5. Swap escrow

The escrow locks SOL on Solana against a lock on the target chain. The secret that claims one leg reveals the key that sweeps the other, so a swap either completes or refunds.

Enabled assets (`asset_chain_tag` and wire asset): `zephyr:ZPH` (`ZPH`), `zephyr:ZSD` (`ZSD`), `zephyr:ZRS` (`ZRS`), `zephyr:ZYS` (`ZYS`). `monero:XMR` is defined in the asset table and is disabled.

Roles: Alice locks SOL and receives the target asset. Bob locks the target asset and receives SOL.

Escrow instructions: `open_swap_public`, `set_ready`, `claim`, `refund`, `punish`, `cancel_mutual`, `settle_public`, `settle_to_pool`, `close_settled_state`, `create_swap`, `fund_swap_from_pool`, `close_unfunded`.

Every escrow transaction is signed with a fresh recent blockhash, never a durable nonce.

## 6. Fees of a swap

| Item | Rule |
| :--- | :--- |
| `deployer_fee_lamports` | `floor(payout_amount * deployer_fee_bps / 10000)` |
| `deployer_fee_bps` | Compile-time parameter of one escrow deployment, at most `200` |
| When the deployer fee is paid | Only on `Claimed`. Returned to Alice on `Refunded` or `Cancelled`, paid to Bob on `Punished` |
| `claim_stipend_lamports` | Funded by Alice, paid to Bob's claim key inside `set_ready` for his claim fees. `0` is allowed |
| What Alice locks | `payout_amount + deployer_fee + claim_stipend` |
| What Bob receives | `payout_amount` on claim plus `claim_stipend` at `set_ready` |
| Maker spread | Inside the quoted price. See the quote's `bid_e8` and `ask_e8` |

Prices are whole units of the asset per 1 SOL scaled by `1e8`. A Zephyr asset has 12 decimals.

## 7. Timelocks and SDK cutoffs

A quote carries `t0_offset_s`, `claim_window_s`, `t2_offset_s` and `target_min_conf`.

| Constant | Value (seconds) | Meaning |
| :--- | :--- | :--- |
| `MIN_CLAIM_WINDOW` | `1200` | Protocol floor of the claim window |
| `MIN_REFUND_WINDOW` | `7200` | Protocol floor of the refund window |
| `SDK_CLAIM_WINDOW_FLOOR` | `1800` | SDK floor of the claim window |
| `SDK_T0_FLOOR` | `900` | SDK floor of `t0` |
| `SDK_T0_FLOOR_MAKER_BOB` | `3600` | `t0` floor when the maker is Bob |
| `SDK_CLAIM_CUTOFF` | `600` | Cutoff of the initial `claim` broadcast before the claim deadline |
| `SDK_REFUND_CUTOFF` | `900` | The SDK signs the initial `refund` no later than `t2 - 900`. `refund` is invalid on chain at `now >= t2` |
| `SDK_LOCK_CUTOFF` | `300` | No target-chain lock later than this before `t0` |
| `SDK_CLOCK_SKEW_MAX` | `120` | Largest tolerated device clock skew |
| `RETENTION` | `2592000` | Retention of settled escrow state (30 days) |

Solana facts come from at least `2` independent RPC operators (`SDK_QUORUM_MIN`).

## 8. Swap states

SDK status values: `Open`, `Ready`, `Claimed`, `Refunded`, `Punished`, `Cancelled`, `Unfunded`, `Unknown`.

| State | Meaning | Next action |
| :--- | :--- | :--- |
| `Unfunded` | Initial state of a swap created with `create_swap`, before funding. Not terminal | `fund_swap_from_pool` while `now < t0` moves it to `Open`. At `now >= t0` only `close_unfunded` is valid |
| `Open` | Escrow funded | Counterparty locks on the target chain before `t0` |
| `Ready` | Both legs locked and verified, stipend paid | Bob claims on Solana before the claim deadline |
| `Claimed` | Secret revealed, SOL paid out | Alice sweeps the target-chain output |
| `Refunded` | Alice ran `refund` before `t2`: from `Open` when `t0 <= now < t2`, from `Ready` when `t_claim_deadline <= now < t2` | Bob sweeps his own target-chain lock if he sent one |
| `Punished` | `t2` passed with the swap still `Open` or `Ready`, then `punish` ran (`now >= t2`). The vault is paid to Bob, not to Alice | Stop the driver. Alice lost the escrowed SOL |
| `Cancelled` | `cancel_mutual` co-signed by both parties before `t2`. The vault returns to Alice | Stop the driver |

Terminal on-chain states are exactly `Claimed`, `Refunded`, `Punished` and `Cancelled`. `Unfunded` and `Unknown` are not terminal.

`t2` is a hard deadline for Alice, not a refund trigger. `refund` closes at `now >= t2` and `punish` opens at the same instant. Alice must refund inside the SDK window, which ends at `t2 - 900` (`SDK_REFUND_CUTOFF`). Missing `t2` loses the escrowed SOL to Bob.

## 9. Domain tags

| Tag | Use |
| :--- | :--- |
| `parnote-ext-v3` | `ext_hash` preimage |
| `parnote-ct-v3` | Ciphertext hash |
| `parnote-terms-v3` | Swap terms hash (the swap id) |
| `parnote-pok-v3` | Proofs of knowledge of swap keys |
| `parnote-view-v3` | Shared view key derivation |
| `parnote-maker-quote-v1` | Maker signature over a firm quote |
| `parnote-pow-v1` | Maker proof-of-work digest |
