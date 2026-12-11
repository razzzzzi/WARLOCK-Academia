# Open-Weight Context-Aware OPD Toolkit (`pip-1-4b-GGUF` Reference)

Everything needed to run a 100% open-weight, resumable, deterministic Context Distillation + On-Policy Distillation (OPD) pipeline on a single **80 GB GPU (A100 or H100)**, exporting `imatrix`-quantized GGUF models (`Q4_K_M`, `Q6_K`).

## Contents
- `parnote_opd_pip1_4b.ipynb` - Autonomous Colab H100/A100 80GB notebook (Stages 0 to 6, Drive checkpoints).
- `run_standalone_a100.py` - Standalone Linux/cloud A100/H100 80GB runner (zero Colab dependency).
- `OVERNIGHT_OPD_ARCHITECTURE.md` - Complete 6-stage math & engineering specification.
- `inputs/opd_overnight_engine.py` - Core training/eval engine:
  - Exact `K+1` tail-bucket forward KL (0.0 when `p_S == p_T`)
  - Context Distillation (teacher WITH domain docs -> student WITHOUT domain docs) with strict token-ID concatenation, `final_logit_softcapping`, and live equivalence assertion against `model.forward()`
  - Local BF16 31B `B512` self-repair on the highest teacher-NLL train prompts
  - Precomputed frozen-student anchor `RefKL` (forgetting guard)
  - 2-round on-policy refresh + 4-candidate sweep + Tier-1/Tier-2 winner selection
  - FP32 merge + stratified `imatrix` (`--parse-special`) + `Q4_K_M`/`Q6_K` export
- `inputs/rubric_grader.py` & `inputs/scoring_rubrics.json` - 131 deterministic rubrics (1,195 regexes, stdlib-only grader with `self_test()`).
- `inputs/validate_inputs.py` - Automated leak-guard (ID, SHA-256, 5-gram Jaccard, TF-IDF cosine) and regression suite.
- `inputs/{train_prompts,val_select,test_final}.jsonl` - Clean 3-way split (463 train / 60 val / 60 sealed test; 40% domain core, 30% broad crypto/CLI/dev, 30% general anchors).
- `inputs/skills/` - Public `parnote-protocol/skills` working example of domain docs fed to the teacher.

## Adapting to Your Own Domain (3 Steps)
1. **Keep the 60% general + crypto/CLI foundation:** `broad_crypto_cli` (30%) and `general_anchor` (30%) in `inputs/train_prompts.jsonl` already cover Monero/CryptoNote, Solana, atomic-unit math, Linux/CLI/JSON-RPC, strict formatting, and tool-calling discipline.
2. **Swap the 40% domain core:** Replace `inputs/skills/` with your own domain documentation and replace the `parnote_core` rows in `train_prompts.jsonl`, `val_select.jsonl`, `test_final.jsonl`, and `scoring_rubrics.json` with your own domain tasks (for example: Stratum/XMRig mining, share verification, pool APIs, share-to-credit routing).
3. **Run on 1x A100/H100 80GB:**
   - **Standalone Linux:** `export OPD_WORK_ROOT=/work/opd && python3 -u run_standalone_a100.py`
   - **Colab Pro+:** Upload `inputs/` and `parnote_opd_pip1_4b.ipynb` to `MyDrive/parnote-opd/` and click *Run all*.
   - **Switching model family (e.g. Qwen3.5-9B <- Qwen3.5-27B):** Update `STUDENT_MODEL` and `TEACHER_MODEL` to same-family open-weight models with identical vocabularies.

## License
Apache-2.0.
