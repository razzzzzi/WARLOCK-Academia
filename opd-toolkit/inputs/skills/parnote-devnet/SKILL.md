---
name: parnote-devnet
description: Use only for testing Parnote on the public Devnet release candidate 2 (v0.1.0-devnet-rc2). Covers Devnet program IDs and ELF pins, Devnet service endpoints, the Devnet faucet for test SOL and test Zephyr assets, and the walletd and SDK switches that enable Devnet. Opt-in, load it only when the user says Devnet, testnet, faucet, test funds or rc2. Do not use for Mainnet or real funds, for general protocol or wallet questions (use parnote), or for maker operation (use parnote-maker).
license: Apache-2.0
metadata:
  version: "0.1.0"
  release: v0.1.0-devnet-rc2
  source-repo: parnote-protocol/parnote
---

# Parnote Devnet (rc2)

Everything in this skill is for the Parnote Devnet only: Solana Devnet plus a private Zephyr test chain. Test assets have no value.

## Devnet-only guard

1. **Never reuse a Devnet ID on Mainnet.** No program ID, account address, maker key, signer key, genesis hash, ELF hash or endpoint in this skill is valid on Mainnet. Never copy one into a Mainnet config, a production build or an answer about Mainnet.
2. **Never reuse a key across networks.** A seed, mnemonic or keypair used on Devnet must be treated as public. Never fund it with real assets and never import it into a Mainnet wallet. Use a fresh wallet for Devnet.
3. **Devnet builds are not production builds.** The Devnet programs embed test-only proving material. A production build must not enable the `devnet` feature.
4. **Stop on any Mainnet signal.** If the user mentions real funds, Mainnet, or a non-test address, stop using this skill and say so.
5. **Test-network Zephyr addresses look like real ones.** The Zephyr test chain uses the standard `ZEPHYR...` address prefix. Confirm the network before any transfer.
6. The hard invariants of the `parnote` skill still apply on Devnet: custody, no confirmation over IPC, fail-closed Tor, `signed_quote` echo.

## Drift rule

This skill is a snapshot of one release candidate. If live source code, command output, a registry document or an API response contradicts this skill, the live source or runtime is authoritative. Do not follow the stale skill text. Emit this block once, then continue with the observed behavior:

```text
SKILL DRIFT
expected_by_skill: <what this skill says>
observed: <what the source or runtime shows>
source_path_or_endpoint: <file path, command or endpoint>
```

A pinned program ID or ELF hash that does not match the chain is not drift to accept. It is a failed pin. Stop and report it.

## Reference

Full tables: [references/devnet-rc2.md](references/devnet-rc2.md). Read it for ELF pins, every endpoint, faucet request bodies and web wallet defaults.

## Pinned programs (rc2)

| Program | Program ID |
| :--- | :--- |
| `parnote-pool` | `3gwugYbaw7CtD1kHn4vTSo67ePhR28rvEr6JW2SEY1qG` |
| `parnote-escrow-ed25519` (50 bps, primary) | `BmxMUPLYJKSsPwQtArLHwU29SdELKnvWrcLWAGR7G8mH` |
| `parnote-escrow-ed25519` (100 bps, secondary) | `AbFGJ7KUMaMaqVmkhWfRqwWKJNT6dWo4Qd8Hy4xJUSJY` |

| Item | Value |
| :--- | :--- |
| Release | `v0.1.0-devnet-rc2` |
| Solana cluster genesis hash | `EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG` |
| Frozen address lookup table | `5uSAK9Kvsmq2G1JAdMHx4EAMotpEuKWVdj7FgDq8E7g1` |
| Deployer fee recipient | `AEUEzpf4jVWny16Jhxn8KJKqAtcAWDAoHxkyeJyjJBVc` |
| Default Devnet maker key | `Fy3ebqc8XAYfUe1q5X9ah29aE5rst7KMCjQrYBX3cJBU` |

The SDK verifies each program's ELF length and SHA-256 against the chain before the first swap.

## Endpoints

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
| Solana gateway legs | `https://sol-dev.parnote.org/a`, `https://sol-dev.parnote.org/b` (token required) |
| Public Solana RPC | `https://api.devnet.solana.com` |

## walletd on Devnet

```text
parnote-walletd init
parnote-walletd serve --network devnet --allow-devnet-https-over-tor
```

- `--allow-devnet-https-over-tor` permits `https` DNS endpoints. Traffic still goes through Tor. It is a usage error on any other network.
- With both flags walletd adds the default Devnet maker, Zephyr nodes A and B, the pool mirror and the public Solana RPC leg, unless the policy file sets them.
- Executing a swap needs Solana RPC legs from two distinct operators. The public leg is one. The operator adds the second in `solana_rpc`.
- walletd must be built with its `devnet` feature (on by default). Without it every confirmed intent fails closed with `devnet_engine_not_built`.

## Faucet (Discord Pip primary; web UI retires 2026-12-12 18:00 UTC)

Primary Devnet funding runs via **Pip** in the Parnote Discord (no browser PoW; both `ZEPHYR...` and `ZEPHs...` subaddresses are accepted):

- `/faucet sol <solana_address>` - 0.15 test SOL (once every 12 hours)
- `/faucet zeph <zephyr_address>` - 250 test ZPH (once every 12 hours)
- `/sol-devpack <solana_address>` - one-time 0.5 test SOL starter pack
- `/zephyr-devpack <zephyr_address>` - one-time 500 ZPH, 25 ZSD, 50 ZRS, 15 ZYS starter pack

Legacy web faucet (`https://faucet.parnote.org`, retiring 2026-12-12 18:00 UTC): see [references/devnet-rc2.md](references/devnet-rc2.md) for the PoW HTTP routes (`/api/info`, `/api/challenge`, `/api/drip/sol`, `/api/drip/zph`, `/api/redeem/zephyr`).

## Test flow

1. Create a fresh Devnet wallet. Never reuse a real seed.
2. Get test SOL and test ZPH from the faucet.
3. Start walletd with the two Devnet flags and wait for Tor `READY`.
4. Check `telemetry.nodes` for `agreement` `agree`.
5. Prepare a small swap. The web wallet caps a Devnet swap payout at `1000000000` lamports (1 SOL).
6. Confirm in walletd's confirmer, follow `swap.status`, then fetch and verify the receipt.

## Output rules

- Prefix any answer that contains a Devnet ID or endpoint with the words `Devnet only`.
- Never present a Devnet value as a Mainnet value, and never guess a Mainnet value from a Devnet one.
