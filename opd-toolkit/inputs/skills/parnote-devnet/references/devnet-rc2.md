# Devnet rc2 reference

Devnet only. Nothing in this file is valid on Mainnet.

Program pins and defaults were checked against `walletd/src/profile.rs`, `walletd/src/config.rs`, `walletd/src/quote.rs`, `sdk/parnote-sdk-wasm/src/profile.rs` and `oracle/parnote-oracle-verify/src/snapshot.rs` in the `parnote` repository. Faucet behavior was checked against `services/faucet/faucet.py` in the `parnote-devnet` repository.

## Contents

1. Release
2. Program pins
3. Accounts and keys
4. Service endpoints
5. walletd Devnet defaults
6. Web wallet Devnet defaults
7. Faucet
8. Build features
9. Known rc2 limits

## 1. Release

| Item | Value |
| :--- | :--- |
| Release tag | `v0.1.0-devnet-rc2` |
| Solana cluster | Solana Devnet |
| Cluster genesis hash | `EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG` |
| Target chain | Parnote Zephyr test chain, assets `ZPH`, `ZSD`, `ZRS`, `ZYS` |

## 2. Program pins

| Program | Program ID | ELF length | ELF SHA-256 |
| :--- | :--- | :--- | :--- |
| `parnote-pool` | `3gwugYbaw7CtD1kHn4vTSo67ePhR28rvEr6JW2SEY1qG` | `44056` | `ac4a73c429f0a5a34fc9cc1ee5bce8846e783f7c76de79abdb8d69828ecd5c73` |
| `parnote-escrow-ed25519` (50 bps) | `BmxMUPLYJKSsPwQtArLHwU29SdELKnvWrcLWAGR7G8mH` | `53784` | `062bf8c579e8b0742c51ce13ada7bf073bb570aa0152b9c1237f4d032af535ca` |
| `parnote-escrow-ed25519` (100 bps) | `AbFGJ7KUMaMaqVmkhWfRqwWKJNT6dWo4Qd8Hy4xJUSJY` | not pinned in the SDK profile | listed for display only |

The 50 bps adapter is the primary escrow: `deployer_fee_bps` is `50`. Both programs are deployed immutable. The SDK reads each program's data from at least two operators and requires no upgrade authority, the pinned length and the pinned hash.

## 3. Accounts and keys

| Item | Value |
| :--- | :--- |
| `PoolState` address | `8VcCS4QYriA8CFp64nRVqZitBDtab1GssWL4ojYwcHoa` |
| Frozen address lookup table | `5uSAK9Kvsmq2G1JAdMHx4EAMotpEuKWVdj7FgDq8E7g1` |
| Deployer fee recipient | `AEUEzpf4jVWny16Jhxn8KJKqAtcAWDAoHxkyeJyjJBVc` |
| Default Devnet maker key | `Fy3ebqc8XAYfUe1q5X9ah29aE5rst7KMCjQrYBX3cJBU` |
| Directory signer key | `CkLMJoAbPg5yLcuaKUVQKwFW573bmGwzwhHRxAP8roaq` |
| Oracle root key | `Dbwbot2XH6J9JDhvgBZT7iJsxxMupQj1Dq5g7qHiD1zp` |
| Web build manifest signer | `2sqrNxSPxWFDpkTadTzKjLYgYgB7g87vDBn9Tqcf1waM` |

These are public keys and addresses. No secret key belongs in any repository, config example or chat.

## 4. Service endpoints

| Service | URL |
| :--- | :--- |
| Maker API | `https://maker-api-dev.parnote.org` |
| Pool mirror | `https://mirror-dev.parnote.org` |
| Directory registry | `https://directory-dev.parnote.org/parnote-registry.json` |
| Oracle API | `https://oracle-api-dev.parnote.org` |
| Zephyr node A | `https://zph-dev.parnote.org` |
| Zephyr node B | `https://zph-dev-b.parnote.org` |
| Faucet | `https://faucet.parnote.org` |
| Web wallet | `https://wallet-dev.parnote.org` |
| Solana gateway, group A | `https://sol-dev.parnote.org/a` |
| Solana gateway, group B | `https://sol-dev.parnote.org/b` |
| Public Solana RPC | `https://api.devnet.solana.com` |

The Solana gateway legs need a Bearer token sent in a header. The web wallet reaches group A through its own same-origin path `/rpc/a`, so the browser never holds a token.

## 5. walletd Devnet defaults

Start: `parnote-walletd serve --network devnet --allow-devnet-https-over-tor`.

| Default added by the two flags | Value |
| :--- | :--- |
| Maker | key `Fy3ebqc8XAYfUe1q5X9ah29aE5rst7KMCjQrYBX3cJBU` at host `maker-api-dev.parnote.org` |
| Zephyr node A | `https://zph-dev.parnote.org` |
| Zephyr node B | `https://zph-dev-b.parnote.org` |
| Pool mirror | `https://mirror-dev.parnote.org` |
| Solana RPC leg | `https://api.devnet.solana.com`, operator label `solana-public` |

- An explicit entry in the policy file wins over a default.
- `devnet_default_maker` set to false keeps the default maker out.
- The second Solana RPC operator is the user's choice. Without it the engine reports `solana_rpc_needs_two_operators`.
- `https` endpoints are refused without `--allow-devnet-https-over-tor`. The flag is a usage error unless the network is `devnet`.
- IP literals, `localhost`, single-label names and `.onion` names over `https` are refused.
- `hello` returns a `profile` object with `release`, `pool_program_id`, `escrow_program_id`, `escrow_fee_bps`, `frozen_alt` and `devnet_engine`. Compare it with this file.

## 6. Web wallet Devnet defaults

| Item | Value |
| :--- | :--- |
| Network name | `devnet` |
| Per-swap payout cap | `1000000000` lamports (1 SOL) |
| Default RPC leg 1 | Same-origin path `/rpc/a`, operator label `parnote-devnet`, 12 requests per second |
| Default RPC leg 2 | `https://api.devnet.solana.com`, operator label `solana-public`, 8 requests per second |
| Maker CORS origin allowed by default in a development maker | `https://wallet-dev.parnote.org` |

## 7. Faucet

### 7.1 Discord Pip (primary)

Devnet funding runs through the **Pip** bot in the Parnote Discord. There is no browser proof of work and no redeem code.

| Command | Payout | Limit |
| :--- | :--- | :--- |
| `/faucet sol <solana_address>` | 0.15 test SOL | Once per 12 hours per Discord account and address. Shares the 10 SOL daily cap |
| `/faucet zeph <zephyr_address>` | 250 test ZPH | Once per 12 hours per Discord account and address |
| `/sol-devpack <solana_address>` | 0.5 test SOL | One time per Discord account |
| `/zephyr-devpack <zephyr_address>` | 500 ZPH, 25 ZSD, 50 ZRS, 15 ZYS | One time per Discord account |

Zephyr commands accept both `ZEPHYR...` primary addresses and `ZEPHs...` subaddresses.

### 7.2 Legacy web faucet HTTP API (retires 2026-12-12 18:00 UTC)

Use these routes only until the retirement time. After it, use Pip.

Base URL: `https://faucet.parnote.org`.

| Method and path | Request body | Notes |
| :--- | :--- | :--- |
| `GET /health` | none | Availability booleans |
| `GET /api/info` | none | Amounts, remaining budgets, proof-of-work difficulty, payer address |
| `GET /api/challenge` | none | Returns `nonce`, `difficulty_bits`, `expires_unix`, `ttl_secs` |
| `POST /api/drip/sol` | `solana_address`, `pow_nonce`, `pow_solution` | 0.2 test SOL |
| `POST /api/drip/zph` | `zephyr_address`, `pow_nonce`, `pow_solution` | 250 test ZPH |
| `POST /api/redeem/zephyr` | `zephyr_address`, `code`, `pow_nonce`, `pow_solution` | Starter Pack: 500 ZPH, 25 ZSD, 50 ZRS, 15 ZYS |

Faucet proof of work: find a decimal string `s` so that `SHA-256(nonce || s)` has `18` leading zero bits. A challenge lives 120 seconds and each nonce is accepted once. This is not the maker proof of work.

Legacy web faucet limits:

- Test SOL: one drip per 24 hours per destination address and per client network, within a daily total of 10 SOL.
- Test ZPH: one open drip per 24 hours per Zephyr address (`ZEPHYR...` or `ZEPHs...`).
- Starter Pack: a redeem code of the form `PF-ZPH-XXXX-XXXX`, once per address per code.
- `429`: cooldown or budget reached. `503`: treasury outputs are maturing, retry in about 2 minutes.

Amounts and difficulty are server settings and can change. While the web faucet is live, `GET /api/info` is authoritative for its amounts.

## 8. Build features

| Component | Devnet switch |
| :--- | :--- |
| `parnote-walletd` | Cargo feature `devnet`, on by default |
| `parnote-maker` | Cargo feature `devnet`, on by default. Refuses `env` `prod` when enabled |
| `parnote-sdk-core`, `parnote-ffi-common` | Cargo feature `devnet` enables the Devnet pin override |
| Mobile bindings | `ParnoteClient.newDevnet(...)` exists only in a `devnet` build |
| On-chain programs | Cargo features `devnet-rc2-fee50`, `devnet-rc2-fee100`, `devnet-rc2-pool` |

A production artifact is built without any of these.

## 9. Known rc2 limits

- Devnet is a preview. Services may be reset, paused or replaced by a later release candidate with new program IDs.
- Mainnet has no pinned swap profile. Nothing here predicts Mainnet values.
- The Zephyr test chain uses the standard Zephyr address prefix, so test addresses are not visually distinct from real ones.
