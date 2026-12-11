# walletd API

`parnote-walletd` is the wallet daemon. It holds the keys, owns all swap network traffic and is the only process that can approve a spend. Facts in this file were checked against `walletd/src/proto.rs`, `walletd/src/error.rs`, `walletd/src/daemon.rs`, `walletd/src/config.rs`, `walletd/src/intent.rs`, `walletd/src/frame.rs` and `walletd/src/quote.rs` in the `parnote` repository.

## Contents

1. Command line
2. Framing and envelope
3. Methods
4. Push events
5. `swap.prepare` check order
6. Summary, digest and confirm code
7. Out-of-band confirmation
8. Network rules
9. Escrow object
10. Receipts
11. Policy defaults
12. Error codes

## 1. Command line

| Command | Effect |
| :--- | :--- |
| `parnote-walletd init` | Creates the encrypted keystore |
| `parnote-walletd serve` | Serves the local IPC endpoint |
| `parnote-walletd confirm` | The dialog program used by the `hook` confirmer |
| `parnote-walletd verify-receipt FILE (--pubkey HEX \| --allow-self-signed)` | Offline receipt verification |
| `parnote-walletd version` | Prints the version |

`serve` options: `--data-dir`, `--config`, `--confirmer tty|hook|none`, `--confirm-hook`, `--unlock-tty`, `--passphrase-file`, `--no-tor`, `--network`, `--zephyr-node-a`, `--zephyr-node-b`.

`--no-tor` is offline-only. It skips starting Arti, so the network gate stays offline for the whole run and every network call returns `E_TOR_DOWN`. It is never a clearnet fallback and never a fix for `E_TOR_DOWN`. Do not suggest it to a user who wants to swap.

Exit codes: `0` success, `1` runtime failure, `2` usage error, `3` receipt verification failure, `4` self-consistent receipt whose signer is not a trusted key.

The keystore is unlocked out of band when `serve` starts. There is no unlock method on the socket.

Endpoint: a Unix socket `run/walletd.sock` under the user's Parnote data root on Linux and macOS (peer `uid` must match), a per-user named pipe on Windows. At most `16` connections.

## 2. Framing and envelope

A frame is a `u32` big-endian length followed by that many bytes of one UTF-8 JSON object. Maximum frame size is `65536` bytes. Protocol version is `1`.

```json
{"v":1,"id":7,"method":"swap.prepare","idem":"0123456789abcdef0123456789abcdef","params":{}}
{"v":1,"id":7,"ok":{}}
{"v":1,"id":7,"err":{"code":"E_BOUNDS","detail":{"field":"amount_in","reason":"above_max","limit":"100000000000"}}}
```

- `id` is an integer of at least `1`. `0` is reserved for connection-level errors.
- `idem` is 32 lowercase hex characters. It is required on `swap.prepare` and `swap.cancel`.
- Unknown envelope keys and unknown `params` keys are rejected with `E_PARAMS`. They are never ignored.
- Amounts are base-10 integer strings without sign or leading zeros. Small counts and timestamps are JSON integers. A non-integer number is a frame error.
- A malformed frame is answered with `E_FRAME` and the connection closes.

## 3. Methods

The complete method table has 11 entries. Nothing else is dispatched.

| Method | Params | Result (main keys) |
| :--- | :--- | :--- |
| `hello` | optional `client`, `client_version`, `proto` | `walletd_version`, `proto`, `network`, `tor`, `methods`, `events`, `max_frame`, `intent_ttl_ms`, `locked`, `device_pubkey`, `confirmer`, `net_policy`, `engine`, `zephyr_backend`, `profile` |
| `status` | none | `locked`, `network`, `tor`, `balances`, `active_swaps` |
| `subscribe` | none | `subscribed`, `events`, `net`, then pushes |
| `swap.prepare` | `pair`, `direction`, `amount_in`, `min_out`, `max_slippage_bps`, `maker_id`, `quote_id` | `intent_id`, `state`, `summary`, `summary_digest`, `confirm_code`, `expires_at_ms`, `confirm_via` |
| `swap.cancel` | `intent_id` | `intent_id`, `state` |
| `swap.status` | `intent_id` | `intent_id`, `state`, `reason`, `summary`, `summary_digest`, `confirm_code`, `created_at_ms`, `expires_at_ms`, `escrow` |
| `maker.inventory` | none | `enabled`, `reason`, `balances`, `open_escrows` |
| `receipt.get` | `swap_id` (swap id or intent id) | The signed receipt envelope |
| `receipt.verify` | `receipt`, optional `pubkey` | `valid`, `signature_valid`, `trusted_key_verified`, and more |
| `telemetry.nodes` | none | Node A, Node B and mirror view |
| `maker.market` | optional `maker_id`, optional `asset` | `announcement`, `indicative`, and their error objects |

Parameter types for `swap.prepare`:

| Param | Type | Notes |
| :--- | :--- | :--- |
| `pair` | string | An escrow `asset_chain_tag`, for example `zephyr:ZPH` |
| `direction` | string | `sol_to_zph` or `zph_to_sol` |
| `amount_in` | base-10 string | Lamports for `sol_to_zph`, atomic units for `zph_to_sol` |
| `min_out` | base-10 string | Must be above `0` |
| `max_slippage_bps` | JSON integer | Capped by local policy |
| `maker_id` | string | Base58 maker key known to local policy |
| `quote_id` | string | 32 lowercase hex characters. The client's own reference for the quote it displayed. walletd fetches a fresh firm quote itself and records it in the summary as `firm_quote_id` |

`status.balances` is `null` when unknown. `null` never means zero.

Only the client that prepared an intent may cancel it. Any other client gets `E_STATE`.

## 4. Push events

Pushes arrive only after `subscribe`.

| Event | Params |
| :--- | :--- |
| `net.state` | `tor` (`BOOTSTRAPPING`, `READY`, `BLOCKED`), `seq`, `since_ms`, `reason`, `transport`, `mode` |
| `swap.state` | `intent_id`, `state`, `reason`, `summary_digest`, `at_ms`, `seq`, and `escrow` on executor progress |

## 5. `swap.prepare` check order

Checks run in a fixed order, so the same request in the same state always yields the same code.

1. Params (`E_PARAMS`).
2. `idem` replay (`E_IDEMPOTENT_REPLAY`).
3. Keystore unlocked (`E_LOCKED`).
4. Static policy: served `pair`, `amount_in` range, `min_out`, `max_slippage_bps` cap, known `maker_id` (`E_BOUNDS`).
5. Tor `READY` (`E_TOR_DOWN`).
6. Firm quote fetched by walletd over Tor with `GET /quote` (`E_TOR_DOWN`, `E_MAKER_UNREACHABLE`, `E_QUOTE_STALE`).
7. Maker signature over the `signed_quote` echo, verified with the pinned maker key and walletd's own pinned deployment values. Then quote terms, amount, `quote_id`, fee math and remaining validity (`E_QUOTE_STALE`), quoted output against `min_out` (`E_BOUNDS`), timelock windows (`E_DEADLINE`).
8. Node A and Node B tips over Tor (`E_TOR_DOWN`, `E_NODE_UNREACHABLE`), then their agreement (`E_NODES_DIVERGED`).
9. Tor still `READY` (`E_TOR_DOWN`).
10. Capacity (`E_CAPACITY`), then the intent is recorded and its prompt queued for the confirmer.

A request that fails does not consume its `idem`. Idempotency records are kept for 24 hours.

## 6. Summary, digest and confirm code

```text
summary_digest = SHA-256("parnote-walletd-summary-v1" || 0x00 || JCS(summary))
confirm_code   = format("{:06}", u64_be(summary_digest[0..8]) mod 1000000)
```

`JCS` is the integer-only RFC 8785 subset. A client can recompute both values from the returned `summary` and should refuse to display a summary whose digest or code does not match.

Summary keys include `amount_in`, `min_out`, `quoted_out`, `payout_lamports`, `target_amount`, `deployer_fee_bps`, `deployer_fee_lamports`, `claim_stipend_lamports`, `vault_required_lamports`, `taker_role`, `taker_sol_debit_lamports`, `taker_sol_credit_lamports`, `t0_offset_s`, `claim_window_s`, `t2_offset_s`, `target_min_conf`, `node_a`, `node_b`, `created_at_ms`, `expires_at_ms`.

## 7. Out-of-band confirmation

1. `swap.prepare` returns `confirm_code`. The client shows it with the summary.
2. walletd's confirmer shows the same summary outside the client. It never shows the code or the digest. The user types the code the client shows.
3. Only an exact match approves. The third mismatch cancels the intent.
4. An intent gets one confirmation session. A wrong code, an expired quote, Tor not `READY`, a denial, a timeout or an unavailable confirmer cancels it.
5. An intent not confirmed within `120000` ms is `expired`.

| Confirmer | Use |
| :--- | :--- |
| `tty` (default) | Prompts on the controlling terminal |
| `hook` | Runs a dialog program per prompt. The program only collects input and never receives the code |
| `none` | Approves nothing |

An agent must never act as the confirmer, write a hook that answers by itself, or read the code from one channel to type it into another.

## 8. Network rules

- Every outbound connection goes through the Tor gate. If Tor is not `READY` the answer is `E_TOR_DOWN` and no connection is attempted.
- Tor states: `BOOTSTRAPPING`, `READY`, `BLOCKED`. Recovery from `BLOCKED` passes through `BOOTSTRAPPING`.
- Allowed endpoints are v3 onion services over `http`. Mainnet is onion only.
- walletd reads both Zephyr nodes for every chain fact. Disagreement is `E_NODES_DIVERGED`. A node that is unreachable while Tor is `READY` is `E_NODE_UNREACHABLE`.
- The engine needs Solana RPC legs from at least two distinct operators.
- Outbound HTTP has a total deadline of `120` s through Tor and `60` s per node request.

## 9. Escrow object

`escrow` is `null` until the executor takes the intent.

| Key | Values |
| :--- | :--- |
| `phase` | `negotiating`, `opening`, `locking`, `waiting`, `claiming`, `sweeping`, `refunding`, `settling`, `done`, `failed` |
| `state` | `null`, `Open`, `Ready`, `Claimed`, `Refunded`, `Punished`, `Cancelled`, `Settled` |
| `swap_id`, `escrow_pda` | Terms hash and escrow state address |
| `sig_open`, `sig_set_ready`, `sig_claim`, `sig_refund`, `sig_settle` | walletd's own transaction signatures |
| `zephyr_lock_txid`, `zephyr_sweep_txid`, `zephyr_confirmations` | Target-chain facts |
| `t_ready_deadline`, `t_claim_deadline`, `t2` | Unix seconds |
| `error_code`, `error_reason` | Set when `phase` is `failed` |

`state` is display only. The engine decides from its own quorum observation of the chain. A swap interrupted by a restart resumes from its write-ahead log and reports `reason` `resumed_from_wal`. It is never negotiated again.

## 10. Receipts

A receipt is a JSON record of one finished swap signed with the walletd device key.

```text
signed message = "parnote-walletd-origin-receipt-v2" || 0x00 || JCS(receipt)
envelope       = {"format":"parnote-walletd-origin-receipt","v":2,"receipt":{...},"device_pubkey":"<64 hex>","sig":"<128 hex>"}
```

Terminal `outcome` values: `completed`, `refunded`, `never_opened`, `punished`.

The envelope's own `device_pubkey` proves nothing. A receipt is `valid` only against a pinned key: `--pubkey` offline, or the pinned or own device key over IPC.

## 11. Policy defaults

Every bound lives in the local policy file `walletd.json`, never in a request. Unknown keys are rejected. An agent must not edit this file to make a request pass.

| Key | Default |
| :--- | :--- |
| `served_assets` | `zephyr:ZPH`, `zephyr:ZSD`, `zephyr:ZRS`, `zephyr:ZYS` |
| `sol_in` | `10000000` to `100000000000` lamports |
| `asset_in` | `1000000000` to `100000000000000000` atomic units |
| `max_slippage_bps` | `300` |
| `quote_min_remaining_ms` | `15000` |
| `min_t0_offset_s` | `1800` |
| `min_claim_window_s` | `600` |
| `max_node_height_skew` | `2` |
| `max_prepared_intents` | `8` |
| `swap_step_interval_s` | `10` |
| `makers`, `solana_rpc` | empty |
| `zephyr_node_a`, `zephyr_node_b`, `mirror_url` | `null` |

## 12. Error codes

Errors are `{"code":"E_*","detail":{...}}`. There are 20 codes.

| Code | Meaning |
| :--- | :--- |
| `E_FRAME` | Malformed frame. The connection closes |
| `E_VERSION` | Unsupported protocol version |
| `E_METHOD` | Unknown method, including any `swap.confirm` |
| `E_PARAMS` | Missing, extra or ill-typed field |
| `E_LOCKED` | Keystore locked |
| `E_BOUNDS` | Value outside local policy |
| `E_QUOTE_STALE` | Firm quote mismatched, expiring or expired |
| `E_NODES_DIVERGED` | Node A and Node B disagree, or none configured |
| `E_TOR_DOWN` | Tor not `READY`. No network call was made |
| `E_DEADLINE` | Quote timelocks unsafe |
| `E_IDEMPOTENT_REPLAY` | `idem` already used by a request that changed state |
| `E_INTENT_EXPIRED` | Intent not confirmed within its lifetime |
| `E_CONFIRM_MISMATCH` | Confirmer returned a wrong code |
| `E_CONFIRM_DENIED` | Confirmer denied, timed out or is unavailable |
| `E_NOT_FOUND` | Unknown intent, swap or receipt |
| `E_STATE` | Object not in a state that allows the operation |
| `E_CAPACITY` | A bounded table is full |
| `E_MAKER_UNREACHABLE` | Tor is `READY` but the maker failed |
| `E_NODE_UNREACHABLE` | Tor is `READY` but a Zephyr node failed |
| `E_INTERNAL` | Unexpected internal failure |
