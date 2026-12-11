#!/usr/bin/env python3
"""Standalone GCP Spot A100-80GB runner for Parnote pip-1-4b-GGUF overnight OPD pipeline.

Runs the exact dual-audited v4 Stages 0-6 from opd_overnight_engine.py on local SSD
without Colab/Drive FUSE overhead. Fully resumable via atomic .done.json checkpoints.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

os.environ["CUBLAS_WORKSPACE_CONFIG"] = ":4096:8"

WORK_ROOT = Path(os.environ.get("OPD_WORK_ROOT", "/work/opd"))
INPUTS_DIR = WORK_ROOT / "inputs"
RUN_ID = os.environ.get("OPD_RUN_ID", "pip1_4b_overnight_v1")
RUN_DIR = WORK_ROOT / "runs" / RUN_ID
LOCAL_WORK = WORK_ROOT / "tmp_work"

STUDENT_MODEL = "google/gemma-4-E4B-it"
TEACHER_MODEL = "google/gemma-4-31B-it"
ALLOW_4BIT_TEACHER = False
LLAMA_CPP_COMMIT = "b13156"

SEED = 42
ROLLOUT_SEEDS_R1 = [42, 143]
ROLLOUT_SEEDS_R2 = [271, 389]
EVAL_SEEDS = [42, 143, 271]
TOP_K_LOGPROBS = 32
LOGIT_CHUNK_TOKENS = 256
STUDENT_MAX_SEQ_LEN = 4096
TEACHER_MAX_SEQ_LEN = 8192
LLAMA_PARALLEL_SLOTS = 4
SELF_REPAIR_TOP_FRAC = 0.30

SWEEP_CANDIDATES = [
    {"name": "C1_conservative", "r": 16, "alpha": 32, "lr": 6e-5, "ref_kl": 0.25, "epochs": 1},
    {"name": "C2_balanced",     "r": 16, "alpha": 32, "lr": 8e-5, "ref_kl": 0.15, "epochs": 2},
    {"name": "C3_capacity",     "r": 32, "alpha": 64, "lr": 6e-5, "ref_kl": 0.15, "epochs": 2},
    {"name": "C4_low_refkl",    "r": 32, "alpha": 64, "lr": 8e-5, "ref_kl": 0.08, "epochs": 2},
]
EXPORT_QUANTS = ["Q4_K_M", "Q6_K"]

MAX_CRITICAL_FAILS = 0
MAX_DEGEN_DELTA = 1
MAX_GENERAL_DROP = 0.01

CONFIG_HASH = hashlib.sha256(json.dumps({
    "student": STUDENT_MODEL, "teacher": TEACHER_MODEL, "seed": SEED,
    "top_k": TOP_K_LOGPROBS, "t_max": TEACHER_MAX_SEQ_LEN, "s_max": STUDENT_MAX_SEQ_LEN,
    "allow_4bit": ALLOW_4BIT_TEACHER, "llama_commit": LLAMA_CPP_COMMIT,
    "repair_frac": SELF_REPAIR_TOP_FRAC,
}, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def main() -> None:
    random.seed(SEED)
    for d in [RUN_DIR, RUN_DIR / "rollouts", RUN_DIR / "teacher_cache", RUN_DIR / "candidates", RUN_DIR / "export", LOCAL_WORK]:
        d.mkdir(parents=True, exist_ok=True)

    import numpy as np
    import torch

    np.random.seed(SEED)
    torch.manual_seed(SEED)
    torch.cuda.manual_seed_all(SEED)
    torch.backends.cudnn.deterministic = True
    torch.backends.cudnn.benchmark = False
    torch.use_deterministic_algorithms(True, warn_only=True)

    assert torch.cuda.is_available(), "No CUDA GPU detected!"
    gpu_name = torch.cuda.get_device_name(0)
    vram_gb = torch.cuda.get_device_properties(0).total_memory / (1024**3)
    cuda_ver = torch.version.cuda or "unknown"
    print(f"[GPU] {gpu_name} | VRAM: {vram_gb:.1f} GiB | CUDA: {cuda_ver} | CONFIG_HASH={CONFIG_HASH}", flush=True)

    if vram_gb < 75.0 and not ALLOW_4BIT_TEACHER:
        raise RuntimeError(f"VRAM is {vram_gb:.1f} GiB (< 75 GiB required for lossless BF16 31B teacher).")
    teacher_4bit = vram_gb < 75.0

    if str(INPUTS_DIR) not in sys.path:
        sys.path.insert(0, str(INPUTS_DIR))
    import opd_overnight_engine as eng
    import rubric_grader

    def stage_done(name: str) -> bool:
        p = RUN_DIR / f"{name}.done.json"
        if not p.exists():
            return False
        meta = json.loads(p.read_text(encoding="utf-8"))
        if meta.get("config_hash") != CONFIG_HASH:
            raise RuntimeError(f"Config hash mismatch on {name}: {meta.get('config_hash')} != {CONFIG_HASH}")
        return True

    def mark_stage_done(name: str, meta: dict) -> None:
        meta.update({
            "config_hash": CONFIG_HASH,
            "gpu_name": gpu_name,
            "teacher_4bit": teacher_4bit,
            "completed_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })
        eng.atomic_write_json(RUN_DIR / f"{name}.done.json", meta)
        print(f"[CHECKPOINT SAVED] {name}.done.json", flush=True)

    # === STAGE 0: Inputs, Self-Test, Leak-Guard & llama.cpp Build ===
    train_path = INPUTS_DIR / "train_prompts.jsonl"
    val_path = INPUTS_DIR / "val_select.jsonl"
    test_path = INPUTS_DIR / "test_final.jsonl"
    rubrics_path = INPUTS_DIR / "scoring_rubrics.json"
    skills_dir = INPUTS_DIR / "skills"
    server_log = LOCAL_WORK / "llama_server.log"

    rubrics_obj = json.loads(rubrics_path.read_text(encoding="utf-8"))
    st_res = rubric_grader.self_test(rubrics_obj)
    assert not st_res.get("failures"), f"rubric_grader.self_test FAILED: {st_res['failures'][:5]}"
    print(f"[GRADER SELF-TEST OK] {st_res['tasks']} tasks, {st_res['patterns']} patterns, 0 failures", flush=True)

    train_rows = [json.loads(l) for l in train_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    val_rows = [json.loads(l) for l in val_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    test_rows = [json.loads(l) for l in test_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    skill_buckets = eng.load_skill_buckets(skills_dir)

    llama_dir = WORK_ROOT / "llama.cpp"
    llama_bin = llama_dir / "build/bin"

    def smoke_test_llama() -> bool:
        if not (llama_bin / "llama-server").exists():
            return False
        env = os.environ.copy()
        env["LD_LIBRARY_PATH"] = f"{llama_bin}:{env.get('LD_LIBRARY_PATH', '')}"
        r_ver = subprocess.run([str(llama_bin / "llama-server"), "--version"], env=env, capture_output=True, text=True)
        r_hlp = subprocess.run([str(llama_bin / "llama-server"), "--help"], env=env, capture_output=True, text=True)
        hlp = (r_hlp.stdout or "") + (r_hlp.stderr or "")
        return r_ver.returncode == 0 and "--flash-attn" in hlp and "--reasoning-budget" in hlp and (llama_dir / "convert_hf_to_gguf.py").exists()

    if not smoke_test_llama():
        print(f"[STAGE 0] Building llama.cpp {LLAMA_CPP_COMMIT} (sm_80;sm_90, GGML_NATIVE=OFF)...", flush=True)
        subprocess.run(["rm", "-rf", str(llama_dir)], check=True)
        subprocess.run(["git", "clone", "--depth", "1", "--branch", LLAMA_CPP_COMMIT, "https://github.com/ggml-org/llama.cpp", str(llama_dir)], check=True)
        subprocess.run([
            "cmake", "-B", str(llama_dir / "build"), str(llama_dir),
            "-DGGML_CUDA=ON", "-DGGML_NATIVE=OFF", "-DCMAKE_CUDA_ARCHITECTURES=80;90", "-DLLAMA_CURL=OFF",
        ], check=True)
        subprocess.run([
            "cmake", "--build", str(llama_dir / "build"), "--config", "Release", "-j",
            "--target", "llama-server", "llama-quantize", "llama-imatrix", "llama-perplexity",
        ], check=True)
        assert smoke_test_llama(), "Built llama.cpp failed smoke test!"
        print("[STAGE 0] llama.cpp built and smoke-tested OK.", flush=True)

    os.environ["LD_LIBRARY_PATH"] = f"{llama_bin}:{os.environ.get('LD_LIBRARY_PATH', '')}"

    vanilla_gguf = RUN_DIR / "vanilla_student_Q4_K_M.gguf"
    if not vanilla_gguf.exists():
        print("[STAGE 0] Exporting vanilla student Q4_K_M GGUF...", flush=True)
        eng.merge_and_quantize_gguf(STUDENT_MODEL, None, llama_dir, LOCAL_WORK, vanilla_gguf, quant="Q4_K_M")

    mark_stage_done("stage_00_preflight", {"train_n": len(train_rows), "val_n": len(val_rows), "test_n": len(test_rows)})

    # === STAGE 1: Baseline Eval + Paired 12-Prompt Teacher Gate ===
    baseline_val_path = RUN_DIR / "baseline_val_metrics.json"
    if stage_done("stage_01_teacher_gate"):
        baseline_val = json.loads(baseline_val_path.read_text(encoding="utf-8"))
        print(f"[SKIP] Stage 1 done. Baseline val_select: {baseline_val}", flush=True)
    else:
        from transformers import AutoTokenizer
        tok_s = AutoTokenizer.from_pretrained(STUDENT_MODEL)
        tok_t = AutoTokenizer.from_pretrained(TEACHER_MODEL)
        assert tok_s.get_vocab() == tok_t.get_vocab(), "Tokenizer vocab mismatch!"
        assert tok_s.all_special_ids == tok_t.all_special_ids, "Special token ID mismatch!"
        eng.verify_gemma4_special_tokens(tok_s)

        baseline_val = eng.evaluate_gguf_on_split(
            llama_bin, vanilla_gguf, val_rows, rubrics_path, INPUTS_DIR,
            EVAL_SEEDS, RUN_DIR / "rollouts" / "baseline_val.jsonl", log_path=server_log, slots=LLAMA_PARALLEL_SLOTS,
        )
        eng.atomic_write_json(baseline_val_path, baseline_val)
        print(f"[BASELINE VAL_SELECT] {baseline_val}", flush=True)

        gate_slice = [r for r in val_rows if r["bucket"] == "parnote_core"][:12]
        gate_ids = {r["id"] for r in gate_slice}
        task_map = {t["id"]: t for t in rubrics_obj["tasks"]}
        b_rows = [json.loads(l) for l in (RUN_DIR / "rollouts" / "baseline_val.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        s_scores = [float(rubric_grader.grade(r, task_map[r["rubric_id"]], rubrics_obj)["score"]) for r in b_rows if r["id"] in gate_ids]
        s_mean_12 = sum(s_scores) / max(1, len(s_scores))

        eng.assert_free_vram_gb(40.0 if teacher_4bit else 70.0)
        teacher = eng.load_hf_model_verified(TEACHER_MODEL, load_4bit=teacher_4bit, dtype=torch.bfloat16, device_map={"": 0})
        teacher.eval()
        stop_ids, turn_end_id = eng.get_turn_stop_ids(tok_s, teacher)
        t_scores = []
        try:
            with torch.inference_mode():
                for r in gate_slice:
                    t_sys = skill_buckets.get(r.get("skill_bucket", "none"), eng.NEUTRAL_SYSTEM_PROMPT)
                    inp = eng.tokenize_prompt_no_double_bos(tok_s, t_sys, r["prompt"]).unsqueeze(0).to(teacher.device)
                    out = teacher.generate(input_ids=inp, max_new_tokens=1024, do_sample=False, eos_token_id=stop_ids, pad_token_id=turn_end_id)
                    raw_ans = tok_s.decode(out[0, inp.shape[1]:], skip_special_tokens=False)
                    clean_ans = eng.strip_thought_channel(raw_ans)
                    v = rubric_grader.grade({"content_full": clean_ans, "tool_calls": [], "finish_reason": "stop"}, task_map[r["rubric_id"]], rubrics_obj)
                    t_scores.append(float(v["score"]))
        finally:
            del teacher
            eng.free_gpu_memory()

        t_mean_12 = sum(t_scores) / max(1, len(t_scores))
        print(f"[PRE-FLIGHT GATE] Teacher 31B+skill={t_mean_12:.3f} vs Student 4B no-skill={s_mean_12:.3f}", flush=True)
        assert t_mean_12 > s_mean_12 + 0.15 or t_mean_12 >= 0.85, f"Pre-flight gate FAILED: {t_mean_12:.3f} vs {s_mean_12:.3f}"
        mark_stage_done("stage_01_teacher_gate", {"teacher_12": round(t_mean_12, 4), "student_12": round(s_mean_12, 4)})

    # === STAGE 2: Round 1 Collection + Context Distillation Cache + Local 31B Self-Repair ===
    r1_manifest_path = RUN_DIR / "teacher_cache" / "manifest_r1.json"
    if stage_done("stage_02_round1_cache"):
        manifest_r1 = json.loads(r1_manifest_path.read_text(encoding="utf-8"))
        print(f"[SKIP] Stage 2 done ({len(manifest_r1)} cached samples).", flush=True)
    else:
        r1_rollouts = eng.collect_rollouts_parallel(
            llama_bin, vanilla_gguf, train_rows, ROLLOUT_SEEDS_R1,
            RUN_DIR / "rollouts" / "round1_train.jsonl", log_path=server_log, slots=LLAMA_PARALLEL_SLOTS, reasoning_none=True,
        )
        manifest_r1 = eng.cache_teacher_logprobs_and_self_repairs(
            STUDENT_MODEL, TEACHER_MODEL, teacher_4bit, r1_rollouts, skill_buckets,
            RUN_DIR / "teacher_cache", r1_manifest_path, top_k=TOP_K_LOGPROBS, chunk_tokens=LOGIT_CHUNK_TOKENS,
            student_max_len=STUDENT_MAX_SEQ_LEN, teacher_max_len=TEACHER_MAX_SEQ_LEN,
            self_repair_top_frac=SELF_REPAIR_TOP_FRAC, generate_self_repairs=True, seed=SEED,
        )
        eng.precompute_anchor_ref_logprobs(
            STUDENT_MODEL, manifest_r1, RUN_DIR / "teacher_cache", top_k=TOP_K_LOGPROBS, chunk_tokens=LOGIT_CHUNK_TOKENS
        )
        mark_stage_done("stage_02_round1_cache", {"samples": len(manifest_r1)})

    # === STAGES 3 & 4: Round 1 LoRA-v1 + Round 2 On-Policy Refresh ===
    v1_adapter_dir = RUN_DIR / "candidates" / "v1_base"
    r12_manifest_path = RUN_DIR / "teacher_cache" / "manifest_r12.json"
    if stage_done("stage_03_round1_v1"):
        print("[SKIP] Stage 3 (v1_base) already done.", flush=True)
    else:
        t_meta = eng.train_lora_candidate(
            STUDENT_MODEL, manifest_r1, RUN_DIR / "teacher_cache", v1_adapter_dir,
            lora_r=16, lora_alpha=32, lr=8e-5, ref_kl_w=0.15, epochs=1, seed=SEED, chunk_tokens=LOGIT_CHUNK_TOKENS,
        )
        mark_stage_done("stage_03_round1_v1", t_meta)

    if stage_done("stage_04_round2_refresh"):
        manifest_r12 = json.loads(r12_manifest_path.read_text(encoding="utf-8"))
        print(f"[SKIP] Stage 4 (Round 2 refresh) done ({len(manifest_r12)} combined samples).", flush=True)
    else:
        v1_gguf = LOCAL_WORK / "v1_base_Q4_K_M.gguf"
        eng.merge_and_quantize_gguf(STUDENT_MODEL, v1_adapter_dir, llama_dir, LOCAL_WORK, v1_gguf, quant="Q4_K_M")

        by_pid: dict[str, list[float]] = {}
        for m in manifest_r1:
            if m["kind"] == "onpolicy_rollout":
                by_pid.setdefault(m["case_id"], []).append(m["teacher_nll"])
        ranked_pids = [pid for _, pid in sorted(((sum(v) / len(v), k) for k, v in by_pid.items()), reverse=True)][:160]
        refresh_prompts = [r for r in train_rows if r["id"] in set(ranked_pids)]

        r2_rollouts = eng.collect_rollouts_parallel(
            llama_bin, v1_gguf, refresh_prompts, ROLLOUT_SEEDS_R2,
            RUN_DIR / "rollouts" / "round2_refresh.jsonl", log_path=server_log, slots=LLAMA_PARALLEL_SLOTS, reasoning_none=True,
        )
        if v1_gguf.exists():
            v1_gguf.unlink()

        r2_manifest_tmp = RUN_DIR / "teacher_cache" / "manifest_r2.json"
        manifest_r2 = eng.cache_teacher_logprobs_and_self_repairs(
            STUDENT_MODEL, TEACHER_MODEL, teacher_4bit, r2_rollouts, skill_buckets,
            RUN_DIR / "teacher_cache", r2_manifest_tmp, top_k=TOP_K_LOGPROBS, chunk_tokens=LOGIT_CHUNK_TOKENS,
            student_max_len=STUDENT_MAX_SEQ_LEN, teacher_max_len=TEACHER_MAX_SEQ_LEN,
            self_repair_top_frac=0.15, generate_self_repairs=True, seed=SEED + 1000,
        )
        dedup = {m["file"]: m for m in manifest_r1 + manifest_r2}
        manifest_r12 = list(dedup.values())
        eng.precompute_anchor_ref_logprobs(
            STUDENT_MODEL, manifest_r12, RUN_DIR / "teacher_cache", top_k=TOP_K_LOGPROBS, chunk_tokens=LOGIT_CHUNK_TOKENS
        )
        eng.atomic_write_json(r12_manifest_path, manifest_r12)
        mark_stage_done("stage_04_round2_refresh", {"r1": len(manifest_r1), "r2": len(manifest_r2), "combined": len(manifest_r12)})

    # === STAGE 5: 4-Candidate Sweep & Automatic Tier-1/Tier-2 Winner Selection ===
    sweep_results: dict[str, dict] = {}
    for cand in SWEEP_CANDIDATES:
        cname = cand["name"]
        ckpt_name = f"stage_05_cand_{cname}"
        cand_dir = RUN_DIR / "candidates" / cname
        metrics_path = cand_dir / "val_metrics.json"
        if stage_done(ckpt_name) and metrics_path.exists():
            sweep_results[cname] = json.loads(metrics_path.read_text(encoding="utf-8"))
            print(f"[SKIP] Candidate {cname}: {sweep_results[cname]}", flush=True)
            continue

        print(f"\n=== SWEEP CANDIDATE: {cname} ({cand}) ===", flush=True)
        t_meta = eng.train_lora_candidate(
            STUDENT_MODEL, manifest_r12, RUN_DIR / "teacher_cache", cand_dir,
            lora_r=cand["r"], lora_alpha=cand["alpha"], lr=cand["lr"],
            ref_kl_w=cand["ref_kl"], epochs=cand["epochs"], seed=SEED, chunk_tokens=LOGIT_CHUNK_TOKENS,
        )
        tmp_gguf = LOCAL_WORK / f"{cname}_Q4_K_M.gguf"
        eng.merge_and_quantize_gguf(STUDENT_MODEL, cand_dir, llama_dir, LOCAL_WORK, tmp_gguf, quant="Q4_K_M")

        val_m = eng.evaluate_gguf_on_split(
            llama_bin, tmp_gguf, val_rows, rubrics_path, INPUTS_DIR,
            EVAL_SEEDS, cand_dir / "val_rollouts.jsonl", log_path=server_log, slots=LLAMA_PARALLEL_SLOTS,
        )
        if tmp_gguf.exists():
            tmp_gguf.unlink()
        val_m["train_meta"] = t_meta
        val_m["composite"] = round(0.60 * val_m["parnote_core"] + 0.25 * val_m["broad_crypto_cli"] + 0.15 * val_m["general_anchor"], 4)
        eng.atomic_write_json(metrics_path, val_m)
        sweep_results[cname] = val_m
        mark_stage_done(ckpt_name, val_m)

    tier1_passing = []
    tier2_passing = []
    for cand in SWEEP_CANDIDATES:
        cname = cand["name"]
        m = sweep_results[cname]
        ok_deg = m["degen_count"] <= baseline_val["degen_count"] + MAX_DEGEN_DELTA
        ok_gen = m["general_anchor"] >= baseline_val["general_anchor"] - MAX_GENERAL_DROP
        if m["critical_fails"] <= MAX_CRITICAL_FAILS and ok_deg and ok_gen:
            tier1_passing.append((m["composite"], cname, m))
        elif m["critical_fails"] < baseline_val["critical_fails"] and ok_deg and ok_gen:
            tier2_passing.append((-m["critical_fails"], m["composite"], cname, m))
        else:
            print(f"[GATE REJECT] {cname}: crit={m['critical_fails']} deg={m['degen_count']} gen={m['general_anchor']}", flush=True)

    selection_tier = "TIER_1_ZERO_CRITICAL"
    if tier1_passing:
        tier1_passing.sort(reverse=True)
        best_score, winner_name, winner_metrics = tier1_passing[0]
        for sc, cn, m in tier1_passing:
            if cn == "C1_conservative" and (best_score - sc) <= 0.005:
                winner_name, winner_metrics = cn, m
                break
    elif tier2_passing:
        selection_tier = "TIER_2_FALLBACK"
        tier2_passing.sort(reverse=True)
        _, _, winner_name, winner_metrics = tier2_passing[0]
        print(f"[WARN] TIER-2 FALLBACK ACTIVE: {winner_name} (crit={winner_metrics['critical_fails']} < baseline={baseline_val['critical_fails']})", flush=True)
    else:
        eng.atomic_write_json(RUN_DIR / "SWEEP_HALT_DIAGNOSTIC.json", {"baseline": baseline_val, "candidates": sweep_results})
        raise RuntimeError("ZERO sweep candidates beat baseline criticals + anti-regression gates!")

    eng.atomic_write_json(RUN_DIR / "winner_selection.json", {"tier": selection_tier, "winner": winner_name, "baseline": baseline_val, "candidates": sweep_results})
    print(f"[WINNER SELECTED ({selection_tier})] {winner_name} | composite={winner_metrics['composite']}", flush=True)

    # === STAGE 6: Winning FP32 Merge, Stratified imatrix, Multi-Quant & Sealed test_final ===
    if stage_done("stage_06_final_export"):
        print("[SKIP] Stage 6 already done.", flush=True)
        return

    from transformers import AutoTokenizer
    tok_s = AutoTokenizer.from_pretrained(STUDENT_MODEL)
    winner_adapter = RUN_DIR / "candidates" / winner_name
    fp32_win = LOCAL_WORK / "winner_f32.gguf"
    imatrix_txt = LOCAL_WORK / "imatrix_calib.txt"
    imatrix_dat = RUN_DIR / "export" / "pip-1-4b.imatrix.dat"

    r1_clean = [
        json.loads(l) for l in (RUN_DIR / "rollouts" / "round1_train.jsonl").read_text(encoding="utf-8").splitlines()
        if l.strip()
    ]
    r1_clean = [r for r in r1_clean if r.get("finish_reason") == "stop" and not r.get("hit_budget") and (r.get("content_full") or "").strip()]
    calib_chunks = []
    for bkt, cap in (("parnote_core", 60), ("broad_crypto_cli", 45), ("general_anchor", 45)):
        for r in [x for x in r1_clean if x.get("bucket") == bkt][:cap]:
            prompt_str = eng.apply_chat_template_thinking(tok_s, eng.NEUTRAL_SYSTEM_PROMPT, r["prompt"])
            calib_chunks.append(prompt_str + r["content_full"] + "<turn|>\n")
    imatrix_txt.write_text("\n".join(calib_chunks), encoding="utf-8")

    eng.merge_and_quantize_gguf(STUDENT_MODEL, winner_adapter, llama_dir, LOCAL_WORK, None, keep_fp32_gguf=fp32_win, skip_quant=True)

    env = os.environ.copy()
    env["LD_LIBRARY_PATH"] = f"{llama_bin}:{env.get('LD_LIBRARY_PATH', '')}"
    subprocess.run([
        str(llama_bin / "llama-imatrix"),
        "-m", str(fp32_win), "-f", str(imatrix_txt), "-o", str(imatrix_dat),
        "-c", "512", "--chunks", "150", "--output-frequency", "10", "--parse-special", "-ngl", "999",
    ], env=env, check=True)

    exported_files: dict[str, str] = {}
    for q in EXPORT_QUANTS:
        out_path = RUN_DIR / "export" / f"pip-1-4b-{q}.gguf"
        subprocess.run([
            str(llama_bin / "llama-quantize"), "--imatrix", str(imatrix_dat),
            str(fp32_win), str(out_path), q,
        ], env=env, check=True)
        exported_files[q] = str(out_path)
        print(f"[EXPORTED] {out_path.name} ({out_path.stat().st_size / (1024**3):.2f} GiB)", flush=True)

    if fp32_win.exists():
        fp32_win.unlink()

    final_q4 = Path(exported_files["Q4_K_M"])
    baseline_test = eng.evaluate_gguf_on_split(
        llama_bin, vanilla_gguf, test_rows, rubrics_path, INPUTS_DIR,
        EVAL_SEEDS, RUN_DIR / "export" / "baseline_test_final.jsonl", log_path=server_log, slots=LLAMA_PARALLEL_SLOTS,
    )
    winner_test = eng.evaluate_gguf_on_split(
        llama_bin, final_q4, test_rows, rubrics_path, INPUTS_DIR,
        EVAL_SEEDS, RUN_DIR / "export" / "pip1_4b_test_final.jsonl", log_path=server_log, slots=LLAMA_PARALLEL_SLOTS,
    )

    report = {
        "run_id": RUN_ID,
        "selection_tier": selection_tier,
        "winner_candidate": winner_name,
        "exported_ggufs": exported_files,
        "val_select": {"baseline": baseline_val, "winner": winner_metrics},
        "sealed_test_final": {"baseline": baseline_test, "pip_1_4b_Q4_K_M": winner_test},
    }
    eng.atomic_write_json(RUN_DIR / "export" / "FINAL_REPORT.json", report)

    md_lines = [
        f"# Final Report: `pip-1-4b-GGUF` ({RUN_ID})",
        f"- **Selection Tier:** `{selection_tier}`" + (" (**INSPECT CRITICAL HITS BEFORE PROMOTING!**)" if selection_tier != "TIER_1_ZERO_CRITICAL" else ""),
        f"- **Winning Candidate:** `{winner_name}`",
        f"- **Primary Artifact:** `{exported_files['Q4_K_M']}`",
        "",
        "## Sealed `test_final.jsonl` Results (NO SKILL, k=3)",
        "| Metric | Vanilla `gemma-4-E4B-it` | **`pip-1-4b-Q4_K_M`** |",
        "| :--- | :---: | :---: |",
        f"| `parnote_core` | {baseline_test['parnote_core']:.1%} | **{winner_test['parnote_core']:.1%}** |",
        f"| `broad_crypto_cli` | {baseline_test['broad_crypto_cli']:.1%} | **{winner_test['broad_crypto_cli']:.1%}** |",
        f"| `general_anchor` | {baseline_test['general_anchor']:.1%} | **{winner_test['general_anchor']:.1%}** |",
        f"| Overall pass rate | {baseline_test['pass_rate']:.1%} | **{winner_test['pass_rate']:.1%}** |",
        f"| Critical fails | {baseline_test['critical_fails']} | **{winner_test['critical_fails']}** |",
        f"| Degenerations | {baseline_test['degen_count']} | **{winner_test['degen_count']}** |",
    ]
    (RUN_DIR / "export" / "FINAL_REPORT.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    mark_stage_done("stage_06_final_export", {"winner": winner_name, "sealed_test": winner_test})
    print("\n".join(md_lines), flush=True)


if __name__ == "__main__":
    main()
