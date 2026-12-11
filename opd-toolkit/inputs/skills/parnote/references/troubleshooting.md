# Troubleshooting

Find the exact code first. Never guess a cause from a paraphrase. Codes were checked against `walletd/src/error.rs` and `maker/src/error.rs` in the `parnote` repository. Section 7 was checked against `chains/solana/parnote-escrow-ed25519/src` (`constants.rs`, `state.rs`, `processor/close.rs`), `sdk/parnote-sdk-core/src/keys/mod.rs`, `sdk/parnote-sdk-core/src/adapters/escrow_ed25519/swap/recovery.rs` and `client/src/recover.rs`.

## Contents

1. First checks
2. walletd error codes
3. `E_QUOTE_STALE` reasons
4. `E_NODES_DIVERGED` reasons
5. Maker HTTP errors
6. Stuck swap playbook
7. Seed-only recovery (no local WAL)
8. Things that are never the fix

## 1. First checks

1. `hello`: note `network`, `tor`, `locked`, `confirmer`.
2. `status`: `locked` must be false and `tor` must be `READY`.
3. `telemetry.nodes`: `agreement` must be `agree`.
4. `swap.status` for the intent: read `state`, `reason` and `escrow.phase`.

## 2. walletd error codes

| Code | Cause | Action |
| :--- | :--- | :--- |
| `E_FRAME` | Malformed frame, float, duplicate key or oversized frame | Fix the client encoder, reconnect |
| `E_VERSION` | Wrong `v` | Send `"v":1` |
| `E_METHOD` | Unknown method | Use only the 11 listed methods. There is no `swap.confirm` |
| `E_PARAMS` | Missing, extra or ill-typed field | Read `detail.field` and `detail.reason` |
| `E_LOCKED` | Keystore locked | The user unlocks walletd out of band |
| `E_BOUNDS` | Outside local policy | Read `detail.field`, `detail.reason`, `detail.limit`. Change the request |
| `E_QUOTE_STALE` | Quote mismatched, expiring or expired | See section 3 |
| `E_NODES_DIVERGED` | Zephyr nodes disagree or are not configured | See section 4 |
| `E_TOR_DOWN` | Tor not `READY` | Wait for `net.state` with `tor` `READY` |
| `E_DEADLINE` | Timelocks unsafe (`t0_too_short`, `claim_window_too_short`, `windows_not_disjoint`) | Request a new quote |
| `E_IDEMPOTENT_REPLAY` | `idem` reused | New request, new `idem` |
| `E_INTENT_EXPIRED` | Not confirmed within `120000` ms | Prepare again if the user still wants the swap |
| `E_CONFIRM_MISMATCH` | Wrong code three times | Prepare again only on the user's request |
| `E_CONFIRM_DENIED` | Denied, timed out, or confirmer unavailable | Respect the denial. Check the confirmer if unavailable |
| `E_NOT_FOUND` | Unknown intent, swap or receipt | Check the id |
| `E_STATE` | Wrong state, or not the intent owner | Read `detail.state` |
| `E_CAPACITY` | A bounded table is full | Wait, or cancel an unused intent |
| `E_MAKER_UNREACHABLE` | Maker failed while Tor is `READY` | Read `detail.http_status` and `detail.maker_code`. Try later or another maker |
| `E_NODE_UNREACHABLE` | A Zephyr node failed while Tor is `READY` | Read `detail.node`. Wait |
| `E_INTERNAL` | Unexpected failure | Report `detail.reason`. Do not retry a spend blindly |

## 3. `E_QUOTE_STALE` reasons

| Reason | Meaning |
| :--- | :--- |
| `signed_quote_missing` | The maker sent no signed echo |
| `signed_quote_maker_key_mismatch` | The response names a different maker key than the pinned one |
| `signed_quote_deployment_mismatch` | The quote is bound to another deployment |
| `signed_quote_fields_differ` | An echoed field differs from the response |
| `signed_quote_bad_signature`, `signed_quote_signature_invalid` | Signature malformed or invalid |
| `signed_quote_no_profile` | The network has no pinned swap profile |
| `terms_mismatch`, `amount_mismatch`, `bad_quote_id` | The quote does not match the request |
| `fee_mismatch`, `fee_overflow` | Fee math does not hold |
| `expiring`, `expired_before_confirmation` | Not enough validity left |
| `maker_unavailable` | The maker answered `503` |

A signature or deployment mismatch is a reason to stop using that maker, not a reason to retry.

## 4. `E_NODES_DIVERGED` reasons

`zero_height`, `zero_top_hash`, `same_height_different_top`, `height_skew`, `common_hash_mismatch`, `common_hash_unavailable`, `common_hash_empty`, `lower_tip_reorganized`, `no_common_height`, `unconfigured`.

- `unconfigured`: no node pair is set. The user configures two different nodes.
- `height_skew`: one node is behind. Wait and check again.
- Any hash mismatch: stop. Do not continue on one node.

## 5. Maker HTTP errors

| Code | Action |
| :--- | :--- |
| `INVALID_REQUEST` | Fix the payload. Check integer strings and bounds |
| `POW_INVALID` | Fetch a new quote and solve its challenge. A nonce is single use |
| `RATE_LIMITED` | Wait the number of seconds in `Retry-After` |
| `PRICE_STALE` | The maker's reference feed is stale. Wait or use another maker |
| `PAUSED` | The maker or the asset is paused. Open swaps still continue |
| `CAPACITY_EXHAUSTED` | A maker limit is reached. Wait or use another maker |
| `SPONSOR_UNAVAILABLE` | No sponsorship path. Fund the transaction another way |
| `CONFLICT` | Read swap state before doing anything else |
| `INTERNAL` | Treat as transient. Inspect chain state before a state-changing retry |

## 6. Stuck swap playbook

1. Read `swap.status`. Note `escrow.phase`, `escrow.state`, `escrow.reason` and the deadlines.
2. If `reason` is `waiting_for_tor` or `tor_down_retrying`, the swap resumes by itself when Tor is `READY`. Do nothing.
3. If `phase` is `waiting` or `locking`, compare the current time with `t_ready_deadline`, `t_claim_deadline` and `t2`. Waiting for confirmations is normal.
4. After a walletd restart, a swap resumes from its write-ahead log with `reason` `resumed_from_wal`. Do not prepare the same swap again.
5. If `phase` is `failed`, report `error_code` and `error_reason` exactly. Check on chain whether the escrow was opened before suggesting anything.
6. A swap with no claim ends `Refunded` only if Alice's `refund` lands before `t2` (`Open` and `t0 <= now < t2`, or `Ready` and `t_claim_deadline <= now < t2`). That is the designed outcome, not a loss. Treat `t2` as a hard deadline: at `now >= t2` `refund` is rejected and `punish` opens, which pays the vault to Bob (`Punished`). If the taker is Alice and `t2` is near with the swap still `Open` or `Ready`, keep walletd online with Tor `READY` so the refund can be sent, and tell the user that passing `t2` loses the escrowed SOL.

## 7. Seed-only recovery (no local WAL)

Use this when the device, the wallet directory or the write-ahead log is lost and only the seed remains. If the WAL still exists, restart the wallet instead (section 6, step 4).

**Tool.** The `parnote-recover` binary (built from `client/`) is the only seed-only entry point. `parnote-walletd` has no recovery method and no recovery scan. The user runs the tool and enters the seed through `--secret-file`, `--secret-fd` or `--secret-stdin`. An agent never asks for, reads or relays the seed (hard invariant 1).

- No maker, registry or mirror is contacted. The user supplies `--rpc` at least twice (2 distinct Solana RPC operators), `--target-daemon` and `--target-destination`.
- Read-only by default: it scans and prints a plan per escrow. Nothing is broadcast without `--execute-settle` or `--execute-sweep` (plus `--yes` when not interactive).
- `--execute-sweep` also needs `--ephemeral-wallet-rpc` and `--second-target-daemon` (an independent second daemon). Executing a live (`Open` or `Ready`) plan also needs `--wallet-dir`, where a new recovery WAL is kept, and usually `--follow`.
- `--cluster mainnet` fails closed until Mainnet program pins are published. A test network needs a pins file (load the `parnote-devnet` skill).

**Discovery.** Swap keys are deterministic: `alice_refund_auth` and `bob_claim_auth` are SLIP-0010 keys at `m/44'/501'/20558'/role'/index'`, and the swap scalars derive from the seed, the escrow program id and a 16-byte salt stored in the escrow account. For each role and each index from `0` the tool:

1. Asks `getProgramAccounts` on the escrow program for accounts of `400` bytes (live layout, auth key at offset `40` for Alice or `72` for Bob) and `216` bytes (settled layout, offset `24` or `56`).
2. Reads every candidate again through the 2-operator quorum and decodes it strictly. An RPC disagreement is an error, never a silent skip.
3. Counts an index as used if an account matched or the auth key has finalized signature history. It stops after `20` unused indices in a row (`DEFAULT_GAP_LIMIT`, flag `--gap-limit`). The wallet never allocates an index beyond that window, so the default finds every swap a normal wallet made.

**Plan per role and state.** `sol_to_zph` means the user is Alice (locked SOL). `zph_to_sol` means the user is Bob (locked the Zephyr asset).

| On-chain state | Alice (`sol_to_zph`) | Bob (`zph_to_sol`) |
| :--- | :--- | :--- |
| `Open` | Live: `refund` from `t0`, first broadcast no later than `t2 - 900`. Never signs `set_ready`, so the swap cannot complete | Live: never locks (or locks again). Waits, or runs `punish` at `now >= t2` |
| `Ready` | Live: `refund` once the claim deadline has passed and a fresh local timer of `claim_window + 60` seconds has run, first broadcast no later than `t2 - 900` | Live: `claim` only after his own target-chain lock is verified and no later than `600` seconds before the claim deadline, else `punish` at `now >= t2`. Never co-signs `cancel_mutual` |
| `Claimed` | Sweep: target-chain output, spent with the seed plus the revealed `s_b` | Settle the SOL vault if not yet settled, else nothing |
| `Refunded` | Settle the SOL vault if not yet settled, else nothing | Sweep: his own lock back, spent with the seed plus the revealed `s_a` |
| `Punished` | Nothing. The SOL went to Bob | Settle the SOL vault if not yet settled, else nothing |
| `Cancelled` | Settle the SOL vault if not yet settled, else nothing | Nothing |
| `Unfunded` | Nothing. No funds were in it | Nothing |

A sweep works from the live layout and from the settled layout: both keep the salt, the counterparty keys, the revealed scalar and `zeph_height_hint`. Settlement has no deadline. A recovered party assumes its secret may already be public, which is why it is stricter than a party with a WAL.

**Not recoverable from the seed alone.**

- **Escrow account closed.** The settled layout is kept `2592000` seconds (30 days, `RETENTION_S`) after `settled_at`. After that anyone may run `close_settled_state`. Before that it needs both auth signatures (early co-signed close), and the SDK co-signs only after its own sweep is confirmed. Once closed, the scan returns no item for that swap (signature history only keeps the index counted as used), so the tool cannot build a sweep. A `Claimed` or `Refunded` output that was not swept before the close is out of reach of the tool.
- **`t2` passed without a refund.** `refund` is rejected at `now >= t2`. After `punish` Alice has no action and no revealed scalar exists, so neither party has a sweep branch.
- **Time lost while offline.** A lost WAL does not pause any deadline. Recover well before `t2 - 900`.
- **An unknown `asset_chain_tag`.** The tool aborts for that swap. It never guesses a chain.

## 8. Things that are never the fix

- Editing `walletd.json` to widen a bound so a request passes.
- Disabling Tor, or pointing walletd at a single Zephyr node.
- Re-sending a lock, claim, refund or sweep without reading chain state.
- Asking the user for a seed, mnemonic, passphrase or private key.
- Supplying the confirm code on the user's behalf.
- Reusing a quote, a `quote_id` or an `idem` from an earlier attempt.
