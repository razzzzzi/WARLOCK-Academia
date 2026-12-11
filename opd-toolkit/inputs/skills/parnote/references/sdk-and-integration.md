# SDK and integration

Facts in this file were checked against `sdk/parnote-sdk-core/src/error.rs`, `sdk/parnote-ffi-common/src/error.rs`, `sdk/parnote-ffi-uniffi/src/error.rs`, `sdk/parnote-ffi-uniffi/INTEGRATION.md`, `maker/src/http_api.rs`, `maker/src/pow.rs`, `maker/src/error.rs`, `client/src/main.rs`, `client/src/output.rs` and `web/src/app.js` in the `parnote` repository.

## Contents

1. Crates and bindings
2. Error types
3. Kotlin and Swift error pitfalls
4. Integrator pitfalls
5. Taking a quote from a maker (HTTP)
6. Proof of work
7. Maker error envelope
8. Fee reserve and client-side bounds
9. Reference CLI

## 1. Crates and bindings

| Crate | Target | Notes |
| :--- | :--- | :--- |
| `parnote-sdk-core` | Rust | Deterministic core. No clock, no implicit randomness, no network access |
| `parnote-ffi-common` | Rust | Shared client and swap session (`CommonClient`, `CommonSwapSession`) |
| `parnote-ffi-uniffi` | Android (Kotlin), iOS (Swift) | UniFFI bindings |
| `parnote-ffi-frb` | Flutter (Dart) | `flutter_rust_bridge` bindings |
| `parnote-sdk-wasm` | Browser | Own workspace |

All protocol logic lives in `parnote-sdk-core`. A binding never reimplements lock validation, quorum rules or state transitions. The host app owns transport, storage and user confirmation.

## 2. Error types

`parnote-sdk-core` has one error enum, `Error`, with 13 coarse classes. Callers branch on the class. The string carries human-readable detail and is not a stable contract.

| Class | Meaning | Typical handling |
| :--- | :--- | :--- |
| `Encoding` | Malformed bytes, lengths or encodings | Fix the input |
| `Crypto` | A cryptographic check failed | Abort |
| `Refused` | A rule of the specification refuses the action | Abort. Do not retry |
| `NotYet` | Not allowed yet | Retry later |
| `Rpc` | Transport, HTTP status or JSON-RPC error | Back off and retry |
| `NoEndpoint` | No endpoint eligible for the request | Check endpoint configuration |
| `Quorum` | Too few independent operators agreed | Retry, never lower the quorum |
| `Mirror` | Mirror data does not reproduce the on-chain accumulator | Do not trust that mirror |
| `Wal` | Write-ahead log failure | Fail closed. Reopen with resume |
| `Wallet` | Target-chain wallet error | Retry or surface to the user |
| `Renegotiate` | The swap needs fresh terms and salts | Start a new negotiation |
| `Prover` | Prover or witness generation error | Check prover build features |
| `Config` | Pins, endpoints or feature flags | Fix configuration |

`parnote-ffi-common` exposes `CommonError` and `parnote-ffi-uniffi` exposes `ParnoteError`. Both carry the same 13 classes plus `Other`, each with one `message` field. Display format is `<class>: <message>`, for example `not yet: ...` or `no endpoint: ...`.

## 3. Kotlin and Swift error pitfalls

- The Rust type is `ParnoteError`. In generated Kotlin the exception class is `ParnoteException`, with one subclass per variant such as `ParnoteException.Wal` and `ParnoteException.Refused`. Catch `ParnoteException`. A `catch` clause written for `ParnoteError` will not compile against the generated Kotlin.
- Each variant has a field named `message`, which meets Kotlin's inherited `Throwable.message`. In a binding generated from this crate, the inherited property is overridden and returns the text `message=<detail>`, not the bare detail. Never parse `e.message`. Branch on the variant class.
- Always regenerate bindings from the library you ship and compile them in your app before relying on any property name.
- A foreign exception thrown inside a host callback becomes `ParnoteError.Other`. It does not poison the session.
- A re-entrant call from a callback into the client or a non-cached session method fails with `ParnoteError.Refused`.
- Default builds omit the native witness calculator, so pool proof builders return `ParnoteError.Prover` unless the library is built with the `witnesscalc` feature.

## 4. Integrator pitfalls

1. **Never auto-confirm `NeedsUser`.** When a session step returns `NeedsUser`, pause, show the reason, and call `confirmUser` only after explicit interactive approval.
2. **Transient errors keep the session.** An RPC or wallet callback error during `step` leaves the session intact. Back off and call `step` again. Drop the session and resume only after a fatal WAL error.
3. **Two daemons for lock verification.** Use the dual-daemon lock verdict with two independently operated target-chain daemons. Use the single-daemon verdict only against a local daemon the user operates.
4. **Lock asset binding.** Build and send the lock in exactly the wire asset the SDK passes (`ZPH`, `ZSD`, `ZRS` or `ZYS`). Refuse an asset the wallet does not serve.
5. **WAL head, either path or store.** Supply a separate head path or a head store, never both. Passing both is `ParnoteError.Config`. Keep WAL files out of cloud backups.
6. **Durable key stores are mandatory in production.** Configure the burned-keys store and the key allocator store, each as a path or a callback, never both.
7. **Checked terms token is per client instance.** After a process restart, obtain a new token before opening a new session. Reopen an existing swap with resume.
8. **Fee payer is user-controlled.** A fee payer callback sees the full transaction, including a revealed swap secret after broadcast. Never route it to a third-party relayer.
9. **Sleep-inclusive monotonic clock on Apple platforms.** Supply a clock that keeps advancing across device sleep. A clock that pauses during sleep can delay a refund past its safe window.
10. **Custom HTTP transport duties.** A host transport must validate TLS, disable redirects, block non-public addresses, enforce timeouts and cap body size.
11. **Display the deployer fee before signing.**
12. **Quorum.** Configure at least two distinct RPC operators.

## 5. Taking a quote from a maker (HTTP)

Routes verified in `maker/src/http_api.rs`:

| Method and path | Notes |
| :--- | :--- |
| `GET /health` | Returns `{"ok":true}` |
| `GET /announcement` | JSON by default, raw bytes with `Accept: application/octet-stream`. Verify the raw announcement, the JSON helper fields are informational |
| `GET /quote/indicative` | Optional query `asset`. Signed, non-binding |
| `GET /quote` | Query `direction`, `asset`, and one of `payout_amount` or `target_amount` |
| `POST /swap/init` | Body carries the proof of work, the offer and the `signed_quote` echo. `POST /swap/init?probe=1` is a dry run |
| `POST /swap/confirm` | Returns `{"status":"active"}` |
| `POST /swap/cosign` | Returns `signature_hex` and `signer_pubkey` |
| `POST /swap/sponsor` | Needs proof of work and a session token |

Quote rules:

- `GET /quote` is stateless. It reserves nothing.
- `quote_id` equals `pow_challenge.nonce_hex`. The quote expires at `pow_challenge.expires_at`, at most 120 seconds after issue.
- `signed_quote` is signed by the maker over `"parnote-maker-quote-v1" || 0x00 || JCS(fields)`. Verify it with the pinned maker key and your own pinned deployment values (environment, cluster genesis hash, escrow program, fee tier). Require every echoed field to equal the same field of the response.
- Echo `signed_quote` unchanged in `POST /swap/init`. The maker rejects an echo whose `quote_id` does not match the consumed proof-of-work nonce.
- Verify before showing the quote for confirmation and again before signing or funding.
- Request bodies are capped at 256 KiB and headers at 8 KiB.

## 6. Proof of work

```text
digest = SHA256("parnote-pow-v1" || maker_key[32] || nonce[16] || request_hash[32] || solution)
valid when digest has at least pow_bits leading zero bits
```

The reference solver tries an 8-byte little-endian counter as `solution`. Each nonce is single use. walletd refuses a challenge above `24` bits.

## 7. Maker error envelope

```json
{"error":{"code":"PRICE_STALE","message":"price quote stale or unavailable","correlation_id":"<id>"}}
```

| HTTP | Code | Handling |
| :--- | :--- | :--- |
| `400` | `INVALID_REQUEST` | Fix the request. Not retryable |
| `401` | `POW_INVALID` | Get a new quote and solve again |
| `404` | `NOT_FOUND` | Unknown path, swap or quote |
| `408` | `REQUEST_TIMEOUT` | Retry |
| `409` | `CONFLICT` | State conflict. Read state first |
| `413` | `PAYLOAD_TOO_LARGE` | Shrink the body |
| `429` | `RATE_LIMITED` | Wait for the `Retry-After` header |
| `431` | `HEADERS_TOO_LARGE` | Shrink headers |
| `500` | `INTERNAL` | Transient. Inspect chain state before any state-changing retry |
| `503` | `PRICE_STALE` | Wait or use another maker |
| `503` | `SPONSOR_UNAVAILABLE` | No atomic sponsorship path. Fail closed |
| `503` | `PAUSED` | Maker or asset paused. Use another maker or wait |
| `503` | `CAPACITY_EXHAUSTED` | Maker at a limit. Wait or use another maker |

The code string for a typed `500` is `INTERNAL`. The string `INTERNAL_ERROR` appears only in a serialization fallback body. Match both.

## 8. Fee reserve and client-side bounds

These constants live in the web wallet (`web/src/app.js`). They are client-side rules, not on-chain rules.

| Constant | Value | Rule |
| :--- | :--- | :--- |
| `FEE_RESERVE` | `5000000` lamports (0.005 SOL) | A shield request is refused when `amount + FEE_RESERVE` exceeds the public balance |
| `SWAP_SLIPPAGE_BPS` | `100` | Accepted gap between the indicative price and the binding quote |
| `MAX_CLAIM_STIPEND_LAMPORTS` | `10000000` lamports | Highest claim stipend a swap may carry |

Other wallets should keep an equivalent public SOL reserve, because every Solana transaction needs a public fee payer.

## 9. Reference CLI

`parnote-cli` subcommands: `wallet init`, `wallet address`, `pool deposit`, `pool transfer`, `pool withdraw`, `swap preview`, `swap close-settled`, `receipt inspect`, `derive-from-external`, `derive-target-seed`, `relay-example`, `hardening-status`. A second binary, `parnote-recover`, is the seed-only recovery tool.

Global options: `--json`, `--wallet-dir`, `--secret-file`, `--secret-fd`, `--secret-stdin`, `--reveal-secret`.

- Secrets are never accepted as arguments or environment variables.
- A fund-moving action run without a terminal needs `--yes` plus all three guards: `--max-amount`, `--expected-escrow-program`, `--expected-deployer-fee-bps`.
- With `--json` the output is `{"ok":true,"exit_code":0,"command":...,"data":...}` or `{"ok":false,"exit_code":N,"error":{"code","message"}}`.

| Exit code | Meaning |
| :--- | :--- |
| `0` | Success |
| `2` | Usage or secret-hygiene violation |
| `3` | Safety veto (fee, program or amount guard mismatch) |
| `4` | RPC quorum or transport failure |
| `5` | Confirmation required |
