# Overnight Autonomous Pipeline Architecture: `pip-1-4b-GGUF` (Audited v2)

Updated after independent dual audit by independent dual code audit. All P0 and P1 findings incorporated.

- **Student:** `google/gemma-4-E4B-it` (Apache-2.0)
- **Same-family open-weight teacher:** `google/gemma-4-31B-it` (BF16 on Colab H100 80GB or A100 80GB; Apache-2.0)
- **Output artifact:** `Parnote/pip-1-4b-GGUF` (`pip-1-4b-Q4_K_M.gguf` + `Q6_K`) on Google Drive (`/content/drive/MyDrive/parnote-opd/<RUN_ID>/`).

## 1. Hardware, Reproducibility & Lifecycle Guarantees
- **Primary GPU:** Colab **H100 80GB** (est. 4 to 6 hours with `-np 4` parallel slots, ~80 to 120 CU).
- **Fallback GPU:** Colab **A100 80GB** (est. 6 to 9 hours with `-np 4` parallel slots, ~90 to 135 CU).
- **Fail-closed VRAM check:** Fails immediately if `VRAM < 75 GiB` unless `ALLOW_4BIT_TEACHER = True` is explicitly set (prevents accidental mixed NF4/BF16 cache or wasted CU on L4/40GB).
- **Seeded reproducibility:** Pinned package versions (no `--upgrade`), `torch.manual_seed`, `torch.cuda.manual_seed_all`, `np.random.seed`, `cudnn.deterministic = True`, `torch.use_deterministic_algorithms(True, warn_only=True)`, `CUBLAS_WORKSPACE_CONFIG=:4096:8`. Every checkpoint marker records GPU model, config hash, and `pip freeze` hash, refusing silent cross-GPU/cross-precision resume.
- **Portable `llama.cpp` tarball cache:** Pinned commit, built with `-DGGML_NATIVE=OFF -DCMAKE_CUDA_ARCHITECTURES="80;90"`, packaged as a `.tar.gz` (preserves exec bits + symlinks on Drive FUSE) including `convert_hf_to_gguf.py` + `gguf-py`, keyed by `(commit, cuda_ver, archs)`, with `LD_LIBRARY_PATH` and `--version` smoke-test on restore.
- **Process & VRAM lifecycle:** Dedicated `LlamaServerManager` context manager (kills orphan servers on start, health polls, terminates cleanly, asserts free VRAM before loading 62 GiB BF16 teacher). Temporary FP32 HF merges & FP32 GGUFs live on local `/content` disk and are deleted immediately after each candidate's `Q4_K_M` quantization (keeping only the LoRA adapter).

## 2. Dataset Balance (40 / 30 / 30) & Strict 3-Way Split
- **Three disjoint splits** (zero overlap by ID, normalized SHA-256, and 5-gram Jaccard > 0.7 across `train`, `val_select`, `test_final`, `cases.json`, and `stage2e_broad.json`):
  1. `train_prompts.jsonl` (~450-500 prompts: 40% Parnote invariants, 30% broad crypto/CLI/dev, 30% general anchors & anti-hallucination).
  2. `val_select.jsonl` (Stage 5 winner selection only).
  3. `test_final.jsonl` + `cases.json` (sealed; evaluated ONCE in Stage 6 on the final `imatrix`-quantized artifact).
- **Context Distillation Alignment Invariants (hard asserts):**
  - Tokenize `teacher_prompt_ids`, `student_prompt_ids`, and `resp_ids` **separately** and concatenate token IDs (`prompt_ids + resp_ids`); never re-tokenize concatenated strings (prevents BPE boundary merges).
  - Capture raw token IDs from `llama-server` (including `<|thought>`, `<thought|>`, `<end_of_turn>`) and guard against double BOS.
  - Read logits for response token `j` at `prompt_len_model + j - 1` using each model's own prompt length.
  - Set `TEACHER_MAX_SEQ_LEN = 8192`; if `len(teacher_prompt_ids) + len(resp_ids) > TEACHER_MAX_SEQ_LEN`, drop or trim `resp_ids` identically for BOTH teacher and student before caching.
  - Pre-training NLL sanity assert: verify teacher NLL on 5 sample completions is in `[0.05, 3.0]` (catches off-by-one alignment immediately).
  - Teacher cache key includes `(teacher_model, revision, dtype/4bit, chat_template_hash, top_k, teacher_prompt_hash, resp_ids_hash)`.

## 3. Seven Granular, Atomic, Resumable Stages
All `.done.json` markers are written atomically (`.tmp` -> `fsync` -> `os.replace`) and validated against the run's config hash.
0. **Stage 0 (Preflight):** Drive mount, HF auth, GPU/VRAM fail-closed check, 3-way leak-guard, `llama.cpp` tarball restore/build.
1. **Stage 1 (Teacher Pre-Flight Gate):** Exact tokenizer + special-token equality check AND 40-prompt calibration eval verifying BF16 `gemma-4-31B-it` (with skill) beats vanilla `gemma-4-E4B-it` (no skill). Marker written ONLY after gate passes.
2. **Stage 2 (Round 1 Collection + Teacher Cache):** `K=2` untruncated rollouts via `llama-server -np 4` (streamed incrementally to Drive) + BF16 teacher top-32 float32 logprob cache + precomputed frozen-student base logits on `anchor` samples (for fast `RefKL` without per-step `disable_adapter()`).
3. **Stage 3 (Round 1 LoRA-v1):** Train `v1_base` (`r=16, alpha=32, lr=8e-5, ref_kl=0.15, epochs=1`) with exact `K+1` tail-bucket forward KL + anchor-only `RefKL` + 256-token chunked `lm_head` + runtime assert that zero vision/audio/PLE params are trainable. Quick sanity check on `val_select`.
4. **Stage 4 (Round 2 On-Policy Refresh):** Collect `K=2` fresh rollouts from `v1_base` strictly on `train_prompts.jsonl` failures/borderlines; normalize per-prompt loss weight (`1 / n_rollouts_for_prompt`) to preserve the 40/30/30 balance and prevent overfitting on repeated hard prompts; incrementally cache new teacher logprobs.
5. **Stage 5 (4-Candidate Sweep with Per-Candidate Checkpoints):** Train `C1..C4` (`stage_05_cand_{name}.done.json` per candidate), evaluate each on `val_select` (paired seeds, `k=3`) + anti-regression check. Hard gates: `crit == 0`, `deg <= baseline_deg + 1`, general drop `<= 1.0pp` (prefer `C1` when within noise; halt cleanly with diagnostic report if 0 candidates pass).
6. **Stage 6 (Winning Final Export):** Re-merge winning LoRA adapter to FP32 on local disk -> build disjoint Gemma-4 chat+thought `imatrix` calibration corpus (~150 chunks, `-c 512`, zero overlap with `val_select`/`test_final`/`cases.json`) -> `pip-1-4b-Q4_K_M.gguf` + `Q6_K` -> `llama-perplexity --kl-divergence` (disjoint text) -> re-run hard gates + single sealed evaluation on `test_final.jsonl` + `cases.json` -> write `FINAL_REPORT.json` & `FINAL_REPORT.md` to Drive.
