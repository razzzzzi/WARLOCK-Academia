# Maker operations

Facts in this file were checked against `maker/Cargo.toml`, `maker/src/main.rs`, `maker/src/config.rs`, `maker/src/http_api.rs`, `maker/src/error.rs`, `maker/src/lease.rs` and `maker/src/engine.rs` in the `parnote` repository.

## Contents

1. Binary and build
2. Starting the daemon
3. Config keys
4. Validation rules
5. Public HTTP server
6. Admin socket
7. Status snapshot
8. Operator alerts
9. Runbook

## 1. Binary and build

| Item | Value |
| :--- | :--- |
| Crate and binary | `parnote-maker` |
| Default feature | `devnet` |
| Production build | Built with `--no-default-features`. A binary with the `devnet` feature refuses `env` `prod` |

The daemon hardens its process before reading any secret: core dumps are disabled.

## 2. Starting the daemon

```text
parnote-maker --config <PATH> (--secret-file <PATH> | --secret-fd <FD> | --secret-stdin) [--rpc-file <PATH>]
parnote-maker --validate-only --config <PATH> [--rpc-file <PATH>]
parnote-maker --check-config <PATH> [--rpc-file <PATH>]
parnote-maker --help
parnote-maker --version
```

- The config path may also come from the `PARNOTE_MAKER_CONFIG` environment variable.
- `--secret-file` must be an owner-only regular file, not a symlink.
- `--secret` and `--mnemonic` are refused with exit code `2`.
- `--rpc-file`: one Solana RPC URL per line. Blank lines and lines starting with `#` are skipped. It replaces `solana_rpc_urls` before validation, so keyed URLs never appear in arguments or in the config file.
- The daemon exits non-zero on an unrecoverable WAL write failure so that a supervisor restarts it. Run it under a supervisor.

## 3. Config keys

The config file is JSON. Every key below exists in the `MakerConfig` struct.

### Identity and network

| Key | Meaning |
| :--- | :--- |
| `env` | `dev` or `prod` |
| `cluster_genesis_hash` | Solana cluster genesis hash, base58, 32 bytes |
| `announced_endpoints` | Public endpoints in the announcement. Must not be empty |
| `bind_addr` | Local HTTP bind address |
| `tor_bind_addr` | Optional dedicated listener for Tor traffic |
| `admin_socket_path` | Admin Unix socket path |
| `trust_cloudflare_headers`, `trusted_proxy_cidrs` | Whether and from where `CF-Connecting-IP` is trusted |
| `cors_allowed_origins` | Exact browser origins. `*` is never accepted |
| `escrow_program_id`, `pool_program_id` | Program IDs of this deployment |
| `deployer_fee_bps`, `deployer_fee_recipient` | Compile-time fee tier of the escrow deployment and its recipient |

### Storage

| Key | Meaning |
| :--- | :--- |
| `data_dir` | WAL and state directory, protected by an exclusive lease |
| `head_dir` | WAL head directory for rollback protection. Separate from `data_dir`, not nested |

### Upstreams

| Key | Meaning |
| :--- | :--- |
| `solana_rpc_urls` | Solana RPC quorum. At least 2 distinct operators in live mode |
| `wallet_rpc_urls` | Zephyr wallet RPC workers |
| `ephemeral_wallet_rpc_urls` | Paired 1:1 with `wallet_rpc_urls`, strictly disjoint from them |
| `target_daemon_urls` | Zephyr daemons for dual-daemon verification. Distinct. At least 2 in `prod` |
| `reference_feed_url`, `reference_feed_signing_pubkey_hex` | Price feed and its optional signing key |
| `target_destination`, `settle_destination` | Sweep and settle destinations |
| `jito_bundle_url`, `jito_tip_pubkey`, `jito_tip_lamports` | Atomic bundle submission for sponsorship |
| `sponsor_vk_path`, `sponsor_vk_sha256_hex` | Pinned verifying key for sponsorship |
| `allow_private_urls` | Allows loopback and private URLs. Must be false in `prod` |

### Limits, pricing and risk

See [maker-risk-and-pricing.md](maker-risk-and-pricing.md) for the meaning of each: `min_payout_lamports`, `max_payout_lamports`, `exposure_cap_lamports`, `max_locked_sol_lamports`, `max_open_swaps`, `daily_notional_cap_lamports`, `sol_hot_floor_lamports`, `zph_hot_floor_atomic`, `min_sol_reserve_lamports`, `max_balance_staleness_secs`, `half_spread_bps`, `quote_tolerance_bps`, `max_feed_age_s`, `max_feed_jump_bps`, `max_regime_shift_bps`, `max_pr_age_secs`, `min_reference_price_e8`, `max_reference_price_e8`, `claim_stipend_lamports`, `conf_tiers`, `urgent_fee_max_lamports`, `settle_cost_reserve_lamports`, `daily_fee_budget_lamports`, `sponsor_max_global_rent_lamports`, `sponsor_max_per_requester_rent_lamports`, `assets`, `reserve_ratio_policy`.

### Negotiation and timing

| Key | Meaning |
| :--- | :--- |
| `pow_bits` | Proof-of-work difficulty, `0` to `32`. Above `0` in `prod` |
| `pow_bits_tor` | Extra bits on the Tor listener, default `2`, at most `16` |
| `pow_challenge_ttl_s` | Challenge and firm quote lifetime, `1` to `120` |
| `negotiation_ttl_s` | Lifetime of a pending negotiation, `30` to `60` |
| `gap_limit` | Must equal the SDK gap limit |
| `max_pending_negotiations` | Between `1` and `gap_limit` minus one |
| `max_pending_per_bucket` | Pending negotiations per peer bucket, default `2` |
| `maker_bob_lock_margin_s` | Extra `t0` margin when the maker is Bob, `0` to `1800`, default `600` |
| `ephemeral_call_timeout_s` | Timeout of one ephemeral wallet call, `15` to `900`, default `180` |
| `tick_interval_ms` | Background loop interval, default `500` |
| `include_oracle_memo` | Default memo preference |
| `devnet_pins` | Test-network program pins. Forbidden in `prod` |

## 4. Validation rules

`--validate-only` applies these. A failure prints a `config:` error naming the key.

- `env` is `dev` or `prod`.
- `0 < min_payout_lamports <= max_payout_lamports`.
- `deployer_fee_bps` at most `200`.
- `half_spread_bps` at most `190`. `half_spread_bps` plus the reserve-ratio `extra_half_spread_bps` also at most `190`.
- `quote_tolerance_bps` at most `half_spread_bps`.
- `max_feed_age_s` in `1` to `60`.
- `max_feed_jump_bps` in `1` to `5000`. `max_regime_shift_bps` from `max_feed_jump_bps` to `5000`.
- `max_pr_age_secs` and `max_balance_staleness_secs` in `1` to `3600`.
- `exposure_cap_lamports` from `1` to 15 SOL.
- `max_open_swaps`, `max_locked_sol_lamports`, `daily_notional_cap_lamports`, `daily_fee_budget_lamports` above `0`.
- `conf_tiers` not empty, payouts strictly increasing, confirmations non-decreasing and never below the protocol floor.
- `assets` entries are enabled Zephyr assets, each listed once.
- A cleartext `http` price feed needs a loopback host or `reference_feed_signing_pubkey_hex`.
- In `prod`: `pow_bits` above `0`, `allow_private_urls` false, no `devnet_pins`, at least 2 distinct `target_daemon_urls`.

## 5. Public HTTP server

Routes: `GET /health`, `GET /announcement`, `GET /quote/indicative`, `GET /quote`, `POST /swap/init`, `POST /swap/confirm`, `POST /swap/cosign`, `POST /swap/sponsor`.

| Bound | Value |
| :--- | :--- |
| Request body | 256 KiB |
| Request line plus headers | 8 KiB |
| Header deadline | 5 s |
| Whole request deadline | 10 s |
| Connections per peer bucket | 8 |

Error envelope:

```json
{"error":{"code":"PAUSED","message":"maker temporarily paused for new swaps","correlation_id":"<id>"}}
```

| HTTP | Code |
| :--- | :--- |
| `400` | `INVALID_REQUEST` |
| `401` | `POW_INVALID` |
| `404` | `NOT_FOUND` |
| `408` | `REQUEST_TIMEOUT` |
| `409` | `CONFLICT` |
| `413` | `PAYLOAD_TOO_LARGE` |
| `429` | `RATE_LIMITED` |
| `431` | `HEADERS_TOO_LARGE` |
| `500` | `INTERNAL` |
| `503` | `PRICE_STALE`, `SPONSOR_UNAVAILABLE`, `PAUSED`, `CAPACITY_EXHAUSTED` |

Public messages are fixed and redacted. Responses with status `500` or above are logged with the same `correlation_id`. A serialization fallback body uses the literal code `INTERNAL_ERROR`.

CORS answers only exact allowlisted origins. With `env` `dev` and no `cors_allowed_origins`, one default development origin is allowed. With `env` `prod` and no list, no origin is allowed. Credentials are never allowed.

`POST /swap/init` and `POST /swap/confirm` answer `PAUSED` when the target chain tip is unavailable or stale.

## 6. Admin socket

A Unix socket at `admin_socket_path`, owner-only. The peer must have the same user id. Proxy headers are refused.

| Method and path | Body | Response |
| :--- | :--- | :--- |
| `POST /admin/kill-switch` | none | `{"kill_switch":true}` |
| `POST /admin/resume` | none | `{"kill_switch":false,"paused":false}` |
| `POST /admin/confirm-user` | `swap_id_hex`, optional `action`, `reason`, `tx_hash` | `{"confirmed":true}` |
| `GET /admin/status` | none | Status snapshot |

The only `action` is `refund_from_ready_without_full_timer` (alias `confirm_bob_never_claimed`). It is a clock-risk decision for one swap. Use it only after checking on chain that Bob never claimed.

## 7. Status snapshot

Top-level keys: `paused`, `kill_switched`, `auto_paused`, `auto_pause_reason`, `chain_paused`, `dual_daemon_diverged`, `active_swaps`, `pending_swaps`, `pending_recoveries`, `open_swaps_reserved`, `sol_balance_observed`, `zph_balance_observed`, `assets`, `locked_sol_zph_to_sol_lamports`, `sub_60_conf_exposure_lamports`, `fee_reserve_healthy`, `announcement_seq`, `alerts_count`.

Per asset: `balance_observed`, `available_atomic`, `reserved_atomic`, `hot_floor_atomic`, `feed_configured`, `feed_age_s`, `reserve_ratio_bps`.

## 8. Operator alerts

Alerts are written to standard error with the prefix `OPERATOR_ALERT:`.

| Alert | Meaning | First response |
| :--- | :--- | :--- |
| `WalRollback` | WAL head and WAL disagree | Stop. Do not restore old files. Investigate storage |
| `FsyncFailure` | A durable write failed | Check the disk. The daemon exits for a supervisor restart |
| `ManualConfirmationRequired` | A swap needs an operator decision | Inspect the swap on chain, then `POST /admin/confirm-user` if justified |
| `MempoolStall` | A taker lock sat unmined for 15 minutes | Check for a double spend. Do not refund by hand |
| `DualDaemonDivergence` | Zephyr daemons disagree | Fix the daemons. Intake is paused |
| `KillSwitchEngaged` | Kill switch on | Resume only after the cause is understood |
| `AutoPauseEngaged` | Automatic intake pause, for example low fee reserve | Top up. It clears itself |
| `WalletWorkerHung` | A wallet RPC worker stopped answering | Restart that wallet RPC |
| `HousekeepingCorrupt` | A housekeeping file was corrupt and backed up | Review the backup |
| `RecoveryRetryQueued` | A recovery will be retried | Watch for repeats |

## 9. Runbook

- **Stop taking new swaps:** `POST /admin/kill-switch` or `SIGUSR1`. Confirm with `GET /admin/status` that `kill_switched` is true. Open swaps continue.
- **Resume:** `POST /admin/resume`.
- **Change config:** edit, run `--validate-only`, engage the kill switch, wait until `active_swaps` is `0` if the change touches wallets, programs or directories, then restart.
- **Planned shutdown:** engage the kill switch, wait for `active_swaps` to reach `0`, then send `SIGTERM`. If swaps are still open, leave the daemon running.
- **After a crash:** start the daemon again on the same `data_dir` and `head_dir`. It resumes every swap from its WAL. Never start from a copy or a backup of the WAL.
