#!/usr/bin/env python3
"""Production execution engine for Parnote pip-1-4b-GGUF overnight Colab H100/A100 pipeline (Audited v4).

All P0 & P1 findings from dual dual independent code audits resolved:
- Exact rubric_grader.grade(run, task, rubric) 3-arg call + strict verdict["critical"] indexing.
- Gemma-4 multimodal-safe loader (AutoModelForImageTextToText / AutoModelForCausalLM) with
  output_loading_info=True missing-key assertion.
- Shared lm_head + final_logit_softcapping helper with live equivalence assertion against model.forward().
- Context Distillation token-ID concatenation with enable_thinking=True + double-BOS guard +
  exact <turn|>/<end_of_turn> terminator + 5-sample NLL sanity check.
- Local BF16 31B B512 self-repair using full stop-token list (eos + <turn|>) & per-prompt seeding.
- PEFT exclude_modules as regex string (genuinely excluding vision/audio/PLE towers) + runtime assert.
- LlamaServerManager logs stderr to file, query_llama_server retries transient errors + returns tool_calls.
- Precomputed anchor frozen-student RefKL, disk-space check before FP32 merge, skip_quant support.
"""
from __future__ import annotations

import concurrent.futures
import gc
import hashlib
import json
import math
import os
import random
import shutil
import subprocess
import sys
import time
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np
import torch
import torch.nn.functional as F
from peft import LoraConfig, PeftModel, get_peft_model
from transformers import (
    AutoConfig,
    AutoModelForCausalLM,
    AutoModelForImageTextToText,
    AutoTokenizer,
    BitsAndBytesConfig,
)

NEUTRAL_SYSTEM_PROMPT = "You are a concise, accurate technical assistant."
BUDGET_MSG_SNIPPET = "OK, I have enough to answer now."

GEN_CFG_ROLLOUT = {
    "temperature": 1.0,
    "top_p": 0.95,
    "top_k": 64,
    "min_p": 0.0,
    "presence_penalty": 0.0,
    "repeat_penalty": 1.0,
}


def atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def atomic_append_jsonl(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def load_skill_buckets(skills_dir: Path) -> dict[str, str]:
    def rd(rel: str) -> str:
        return (skills_dir / rel).read_text(encoding="utf-8").strip()

    return {
        "none": NEUTRAL_SYSTEM_PROMPT,
        "bucket_walletd": (
            "You are a concise, accurate technical assistant. Follow the official documentation below strictly.\n\n"
            + rd("parnote/SKILL.md") + "\n\n---\n\n"
            + rd("parnote/references/walletd-api.md") + "\n\n---\n\n"
            + rd("parnote/references/troubleshooting.md")
        ),
        "bucket_protocol": (
            "You are a concise, accurate technical assistant. Follow the official documentation below strictly.\n\n"
            + rd("parnote/SKILL.md") + "\n\n---\n\n"
            + rd("parnote/references/protocol-overview.md") + "\n\n---\n\n"
            + rd("parnote/references/sdk-and-integration.md")
        ),
        "bucket_maker": (
            "You are a concise, accurate technical assistant. Follow the official documentation below strictly.\n\n"
            + rd("parnote-maker/SKILL.md") + "\n\n---\n\n"
            + rd("parnote-maker/references/maker-ops.md") + "\n\n---\n\n"
            + rd("parnote-maker/references/maker-risk-and-pricing.md")
        ),
        "bucket_devnet": (
            "You are a concise, accurate technical assistant. Follow the official documentation below strictly.\n\n"
            + rd("parnote-devnet/SKILL.md") + "\n\n---\n\n"
            + rd("parnote-devnet/references/devnet-rc2.md")
        ),
    }


def free_gpu_memory() -> None:
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.synchronize()
        torch.cuda.empty_cache()


def assert_free_vram_gb(min_gb: float) -> float:
    free_gpu_memory()
    free_b, _ = torch.cuda.mem_get_info(0)
    free_gb = free_b / (1024**3)
    assert free_gb >= min_gb, f"Insufficient free VRAM: {free_gb:.1f} GiB < {min_gb:.1f} GiB required"
    print(f"[VRAM OK] Free: {free_gb:.1f} GiB (>= {min_gb:.1f} GiB)", flush=True)
    return free_gb


def assert_free_disk_gb(path: Path, min_gb: float) -> float:
    path.mkdir(parents=True, exist_ok=True)
    free_gb = shutil.disk_usage(path).free / (1024**3)
    assert free_gb >= min_gb, f"Insufficient free disk on {path}: {free_gb:.1f} GiB < {min_gb:.1f} GiB required"
    return free_gb


class LlamaServerManager:
    """Lifecycle-managed llama-server process with stderr logging and clean VRAM teardown."""

    def __init__(
        self,
        llama_bin_dir: Path,
        model_gguf: Path,
        log_path: Path,
        port: int = 8081,
        slots: int = 4,
        ctx_per_slot: int = 4096,
        reasoning_none: bool = True,
        reasoning_budget: int = 512,
    ):
        self.llama_bin_dir = llama_bin_dir
        self.model_gguf = model_gguf
        self.log_path = log_path
        self.port = port
        self.slots = slots
        self.ctx_per_slot = ctx_per_slot
        self.reasoning_none = reasoning_none
        self.reasoning_budget = reasoning_budget
        self.proc: subprocess.Popen | None = None
        self._log_fh = None

    def _tail_log(self) -> str:
        if not self.log_path.exists():
            return "(no log)"
        lines = self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-30:])

    def __enter__(self) -> "LlamaServerManager":
        subprocess.run(["pkill", "-f", "llama-server"], check=False)
        time.sleep(1)
        free_gpu_memory()
        env = os.environ.copy()
        env["LD_LIBRARY_PATH"] = f"{self.llama_bin_dir}:{env.get('LD_LIBRARY_PATH', '')}"
        cmd = [
            str(self.llama_bin_dir / "llama-server"),
            "-m", str(self.model_gguf),
            "--host", "127.0.0.1",
            "--port", str(self.port),
            "-ngl", "999",
            "-c", str(self.ctx_per_slot * self.slots),
            "-np", str(self.slots),
            "--flash-attn", "on",
            "-ctk", "q8_0", "-ctv", "q8_0",
            "--jinja",
            "--reasoning-budget", str(self.reasoning_budget),
        ]
        if self.reasoning_none:
            cmd += ["--reasoning-format", "none"]
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_fh = open(self.log_path, "w", encoding="utf-8")
        self.proc = subprocess.Popen(cmd, env=env, stdout=self._log_fh, stderr=subprocess.STDOUT)
        for _ in range(120):
            if self.proc.poll() is not None:
                rc = self.proc.returncode
                self.__exit__(None, None, None)
                raise RuntimeError(f"llama-server exited early rc={rc}:\n{self._tail_log()}")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2) as r:
                    if r.status == 200:
                        return self
            except Exception:
                time.sleep(1)
        tail = self._tail_log()
        self.__exit__(None, None, None)
        raise RuntimeError(f"llama-server health timeout on port {self.port}:\n{tail}")

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self._log_fh:
            try:
                self._log_fh.close()
            except Exception:
                pass
            self._log_fh = None
        free_gpu_memory()


def query_llama_server(
    port: int,
    system_prompt: str,
    user_prompt: str,
    seed: int,
    max_tokens: int = 1536,
    cfg: dict | None = None,
    tools: list[dict] | None = None,
    retries: int = 3,
) -> dict:
    c = cfg or GEN_CFG_ROLLOUT
    payload: dict[str, Any] = {
        "model": "default",
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "seed": seed,
        "max_tokens": max_tokens,
        **c,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            t0 = time.monotonic()
            with urllib.request.urlopen(req, timeout=240) as r:
                data = json.loads(r.read().decode("utf-8"))
            dt_ms = int((time.monotonic() - t0) * 1000)
            choice = data["choices"][0]
            msg = choice["message"]
            content = (msg.get("content") or "").strip()
            reasoning = (msg.get("reasoning_content") or "").strip()
            tool_calls = msg.get("tool_calls") or []
            finish = str(choice.get("finish_reason") or "")
            hit_budget = (BUDGET_MSG_SNIPPET in content) or (BUDGET_MSG_SNIPPET in reasoning) or (finish == "length")
            return {
                "content_full": content,
                "reasoning_full": reasoning,
                "tool_calls": tool_calls,
                "finish_reason": finish,
                "hit_budget": hit_budget,
                "dt_ms": dt_ms,
            }
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2 * attempt)
    raise RuntimeError(f"query_llama_server failed after {retries} retries: {last_err}")


def file_sha256_short(path: Path) -> str:
    st = path.stat()
    h = hashlib.sha256(f"{path.name}:{st.st_size}:{int(st.st_mtime)}".encode("utf-8"))
    with open(path, "rb") as f:
        h.update(f.read(65536))
    return h.hexdigest()[:12]


def collect_rollouts_parallel(
    llama_bin_dir: Path,
    model_gguf: Path,
    prompts: list[dict],
    seeds: list[int],
    out_jsonl: Path,
    log_path: Path,
    slots: int = 4,
    port: int = 8081,
    max_tokens: int = 1536,
    use_skill_buckets: dict[str, str] | None = None,
    reasoning_none: bool = True,
    tools_by_rubric: dict[str, list[dict]] | None = None,
) -> list[dict]:
    """Collect rollouts in parallel with incremental JSONL persistence keyed by model hash."""
    model_tag = file_sha256_short(model_gguf)
    existing: dict[tuple[str, int], dict] = {}
    if out_jsonl.exists():
        for line in out_jsonl.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                if r.get("model_tag") == model_tag:
                    existing[(r["id"], int(r["seed"]))] = r
        if not existing:
            out_jsonl.unlink()

    todo = [(p, s) for p in prompts for s in seeds if (p["id"], int(s)) not in existing]
    print(f"[COLLECT] {out_jsonl.name} (model={model_tag}): existing={len(existing)}, todo={len(todo)}", flush=True)
    if not todo:
        return list(existing.values())

    with LlamaServerManager(llama_bin_dir, model_gguf, log_path=log_path, port=port, slots=slots, reasoning_none=reasoning_none):
        def worker(item: tuple[dict, int]) -> dict:
            p, seed = item
            sys_p = NEUTRAL_SYSTEM_PROMPT
            if use_skill_buckets is not None:
                sys_p = use_skill_buckets.get(p.get("skill_bucket", "none"), NEUTRAL_SYSTEM_PROMPT)
            tools = None
            if tools_by_rubric and p.get("rubric_id") in tools_by_rubric:
                tools = tools_by_rubric[p["rubric_id"]]
            res = query_llama_server(port, sys_p, p["prompt"], seed=seed, max_tokens=max_tokens, tools=tools)
            return {
                "id": p["id"],
                "model_tag": model_tag,
                "bucket": p.get("bucket", "unknown"),
                "skill_bucket": p.get("skill_bucket", "none"),
                "rubric_id": p.get("rubric_id"),
                "seed": int(seed),
                "prompt": p["prompt"],
                **res,
            }

        done = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=slots) as ex:
            for row in ex.map(worker, todo):
                atomic_append_jsonl(out_jsonl, row)
                existing[(row["id"], row["seed"])] = row
                done += 1
                if done % 25 == 0 or done == len(todo):
                    print(f"  [COLLECT] {done}/{len(todo)} new rollouts saved", flush=True)
    return list(existing.values())


def load_hf_model_verified(model_id: str, load_4bit: bool = False, dtype=torch.bfloat16, device_map: Any = None):
    """Load Gemma-4 (multimodal or text) with output_loading_info=True and assert zero missing keys."""
    cfg = AutoConfig.from_pretrained(model_id)
    cls = AutoModelForImageTextToText if hasattr(cfg, "text_config") else AutoModelForCausalLM
    kwargs: dict[str, Any] = {"torch_dtype": dtype, "output_loading_info": True}
    if device_map is not None:
        kwargs["device_map"] = device_map
    if load_4bit:
        kwargs["quantization_config"] = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_use_double_quant=True,
            bnb_4bit_compute_dtype=torch.bfloat16,
        )
    model, info = cls.from_pretrained(model_id, **kwargs)
    missing = info.get("missing_keys") or []
    assert not missing, f"Missing keys loading {model_id} with {cls.__name__}: {missing[:10]}"
    if device_map is not None and device_map != "cpu":
        dmap = getattr(model, "hf_device_map", {})
        assert all(str(v) not in ("cpu", "disk") for v in dmap.values()), f"Unexpected CPU/disk offload: {dmap}"
    print(f"[LOADED] {model_id} via {cls.__name__} (0 missing keys)", flush=True)
    return model


def get_turn_stop_ids(tok: AutoTokenizer, model: torch.nn.Module | None = None) -> tuple[list[int], int]:
    """Return (all_stop_token_ids, primary_turn_end_id) including <turn|> / <end_of_turn>."""
    stop_ids: list[int] = []
    if model is not None:
        gc_eos = getattr(getattr(model, "generation_config", None), "eos_token_id", None)
        if isinstance(gc_eos, list):
            stop_ids.extend(int(x) for x in gc_eos)
        elif isinstance(gc_eos, int):
            stop_ids.append(gc_eos)
    vocab = tok.get_vocab()
    turn_end_id = None
    for tok_str in ("<turn|>", "<end_of_turn>"):
        if tok_str in vocab:
            tid = int(tok.convert_tokens_to_ids(tok_str))
            if turn_end_id is None:
                turn_end_id = tid
            if tid not in stop_ids:
                stop_ids.append(tid)
    if tok.eos_token_id is not None and int(tok.eos_token_id) not in stop_ids:
        stop_ids.append(int(tok.eos_token_id))
    primary = turn_end_id if turn_end_id is not None else int(tok.eos_token_id)
    return stop_ids, primary


def strip_thought_channel(raw_text: str) -> str:
    """Strip Gemma-4 <|thought>...<thought|> monologue and trailing turn/eos markers."""
    text = raw_text
    if "<thought|>" in text:
        text = text.split("<thought|>", 1)[1]
    elif "</think>" in text:
        text = text.split("</think>", 1)[1]
    for marker in ("<turn|>", "<end_of_turn>", "<eos>"):
        text = text.replace(marker, "")
    return text.strip()


def apply_chat_template_thinking(tok: AutoTokenizer, system_prompt: str, user_prompt: str) -> str:
    msgs = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    try:
        return tok.apply_chat_template(msgs, add_generation_prompt=True, tokenize=False, enable_thinking=True)
    except TypeError:
        return tok.apply_chat_template(msgs, add_generation_prompt=True, tokenize=False)


def tokenize_prompt_no_double_bos(tok: AutoTokenizer, system_prompt: str, user_prompt: str) -> torch.Tensor:
    prompt_str = apply_chat_template_thinking(tok, system_prompt, user_prompt)
    ids = tok(prompt_str, add_special_tokens=False, return_tensors="pt")["input_ids"][0]
    bos_id = tok.bos_token_id
    if bos_id is not None and len(ids) >= 2:
        assert not (int(ids[0]) == int(bos_id) and int(ids[1]) == int(bos_id)), "Double BOS detected in chat template!"
    return ids


def verify_gemma4_special_tokens(tok: AutoTokenizer) -> None:
    vocab = tok.get_vocab()
    for sp in ("<|thought>", "<thought|>", "<|turn>", "<turn|>", "<end_of_turn>"):
        if sp in vocab:
            enc = tok(sp, add_special_tokens=False)["input_ids"]
            assert len(enc) == 1, f"Special token {sp} split into multiple IDs: {enc}"


def get_text_components(model: torch.nn.Module) -> tuple[torch.nn.Module, torch.nn.Module, float | None]:
    """Return (text_backbone, lm_head, final_logit_softcapping) supporting multimodal Gemma-4 & PEFT."""
    base = model.get_base_model() if hasattr(model, "get_base_model") else model
    cfg = base.config
    text_cfg = getattr(cfg, "text_config", cfg)
    softcap = getattr(text_cfg, "final_logit_softcapping", None) or getattr(cfg, "final_logit_softcapping", None)
    softcap = float(softcap) if softcap is not None else None

    lm_head = getattr(base, "lm_head", None)
    if lm_head is None and hasattr(base, "language_model"):
        lm_head = getattr(base.language_model, "lm_head", None)

    backbone = None
    if hasattr(base, "model") and hasattr(base.model, "language_model"):
        backbone = base.model.language_model
    elif hasattr(base, "language_model") and hasattr(base.language_model, "model"):
        backbone = base.language_model.model
    elif hasattr(base, "model"):
        backbone = base.model

    assert backbone is not None and lm_head is not None, (
        f"Could not resolve text backbone & lm_head on {type(base).__name__}"
    )
    return backbone, lm_head, softcap


def project_logits_with_softcap(hidden: torch.Tensor, lm_head: torch.nn.Module, softcap: float | None) -> torch.Tensor:
    logits = lm_head(hidden).float()
    if softcap is not None and softcap > 0.0:
        logits = torch.tanh(logits / softcap) * softcap
    return logits


def assert_chunked_logits_equivalence(model: torch.nn.Module, sample_ids_1d: torch.Tensor) -> None:
    """Assert once that our backbone + lm_head + softcap matches model(input_ids=...).logits."""
    device = next(model.parameters()).device
    inp = sample_ids_1d[:32].long().unsqueeze(0).to(device)
    backbone, lm_head, softcap = get_text_components(model)
    with torch.inference_mode():
        ref_logits = model(input_ids=inp, use_cache=False).logits[0].float()
        hidden = backbone(input_ids=inp, use_cache=False).last_hidden_state[0]
        our_logits = project_logits_with_softcap(hidden, lm_head, softcap)
        max_diff = float((ref_logits - our_logits).abs().max().item())
    assert max_diff < 5e-2, (
        f"Chunked logits mismatch vs model.forward()! max_diff={max_diff:.4f} (softcap={softcap})"
    )
    print(f"[LOGITS EQUIVALENCE OK] max_diff={max_diff:.5f} (softcap={softcap})", flush=True)


def compute_chunked_topk_and_nll(
    model: torch.nn.Module,
    full_ids_1d: torch.Tensor,
    prompt_len: int,
    resp_len: int,
    top_k: int = 32,
    chunk_tokens: int = 256,
) -> tuple[torch.Tensor, torch.Tensor, float]:
    device = next(model.parameters()).device
    inp = full_ids_1d.long().unsqueeze(0).to(device)
    start_pos = prompt_len - 1
    target_ids = full_ids_1d[prompt_len : prompt_len + resp_len].long().to(device)

    backbone, lm_head, softcap = get_text_components(model)
    topk_idx_chunks = []
    topk_logp_chunks = []
    nll_sum = 0.0

    with torch.inference_mode():
        hidden = backbone(input_ids=inp, use_cache=False).last_hidden_state[0, start_pos : start_pos + resp_len]
        for s in range(0, resp_len, chunk_tokens):
            e = min(resp_len, s + chunk_tokens)
            logits = project_logits_with_softcap(hidden[s:e], lm_head, softcap)
            logp = F.log_softmax(logits, dim=-1)
            vals, idxs = torch.topk(logp, k=top_k, dim=-1)
            topk_idx_chunks.append(idxs.to(torch.int32).cpu())
            topk_logp_chunks.append(vals.to(torch.float32).cpu())
            t_slice = target_ids[s:e].unsqueeze(-1)
            nll_sum += float((-torch.gather(logp, -1, t_slice).squeeze(-1)).sum().item())
            del logits, logp
        del hidden

    return torch.cat(topk_idx_chunks, dim=0), torch.cat(topk_logp_chunks, dim=0), nll_sum / max(1, resp_len)


def cache_teacher_logprobs_and_self_repairs(
    student_id: str,
    teacher_id: str,
    teacher_4bit: bool,
    rollouts: list[dict],
    skill_buckets: dict[str, str],
    cache_dir: Path,
    manifest_out_path: Path,
    top_k: int = 32,
    chunk_tokens: int = 256,
    student_max_len: int = 4096,
    teacher_max_len: int = 8192,
    self_repair_top_frac: float = 0.30,
    generate_self_repairs: bool = True,
    seed: int = 42,
) -> list[dict]:
    """Context Distillation teacher cache + seeded local BF16 31B B512 self-repair on highest-NLL prompts."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    s_tok = AutoTokenizer.from_pretrained(student_id)
    t_tok = AutoTokenizer.from_pretrained(teacher_id)
    assert s_tok.get_vocab() == t_tok.get_vocab(), "Student/teacher vocab mismatch!"
    assert s_tok.all_special_ids == t_tok.all_special_ids, "Student/teacher special ID mismatch!"
    verify_gemma4_special_tokens(s_tok)
    chat_tpl_hash = hashlib.sha256(str(getattr(s_tok, "chat_template", "")).encode("utf-8")).hexdigest()[:12]
    dtype_tag = "nf4" if teacher_4bit else "bf16"

    clean_rollouts = [
        r for r in rollouts
        if r.get("finish_reason") == "stop"
        and not r.get("hit_budget")
        and (r.get("content_full") or "").strip()
    ]
    print(f"[TEACHER CACHE] Clean rollouts: {len(clean_rollouts)}/{len(rollouts)}", flush=True)

    assert_free_vram_gb(40.0 if teacher_4bit else 70.0)
    teacher = load_hf_model_verified(teacher_id, load_4bit=teacher_4bit, dtype=torch.bfloat16, device_map={"": 0})
    teacher.eval()
    stop_ids, turn_end_id = get_turn_stop_ids(s_tok, teacher)
    _, _, softcap = get_text_components(teacher)

    manifest: list[dict] = []
    seen_files: set[str] = set()
    nll_sanity_samples: list[float] = []
    prompt_nlls: dict[str, list[float]] = {}
    prompt_meta: dict[str, dict] = {}
    equiv_checked = False

    try:
        def cache_one(r: dict, kind: str, raw_resp: str) -> dict | None:
            nonlocal equiv_checked
            t_sys = skill_buckets.get(r.get("skill_bucket", "none"), NEUTRAL_SYSTEM_PROMPT)
            s_sys = NEUTRAL_SYSTEM_PROMPT
            t_prompt_ids = tokenize_prompt_no_double_bos(s_tok, t_sys, r["prompt"])
            s_prompt_ids = tokenize_prompt_no_double_bos(s_tok, s_sys, r["prompt"])

            # Guard against duplicate <|thought> prefix if chat template already emitted it
            clean_resp = raw_resp
            t_prompt_str = apply_chat_template_thinking(s_tok, t_sys, r["prompt"])
            if t_prompt_str.endswith("<|thought>\n") and clean_resp.startswith("<|thought>\n"):
                clean_resp = clean_resp[len("<|thought>\n"):]
            elif t_prompt_str.endswith("<|thought>") and clean_resp.startswith("<|thought>"):
                clean_resp = clean_resp[len("<|thought>"):]

            resp_ids = s_tok(clean_resp, add_special_tokens=False, return_tensors="pt")["input_ids"][0]
            if len(resp_ids) == 0:
                return None
            if int(resp_ids[-1]) not in stop_ids:
                resp_ids = torch.cat([resp_ids, torch.tensor([turn_end_id], dtype=resp_ids.dtype)], dim=0)

            if len(t_prompt_ids) + len(resp_ids) > teacher_max_len or len(s_prompt_ids) + len(resp_ids) > student_max_len:
                return None

            t_full = torch.cat([t_prompt_ids, resp_ids], dim=0)
            s_full = torch.cat([s_prompt_ids, resp_ids], dim=0)
            assert torch.equal(t_full[len(t_prompt_ids):], s_full[len(s_prompt_ids):]), "Response span mismatch!"

            if not equiv_checked:
                assert_chunked_logits_equivalence(teacher, t_full)
                equiv_checked = True

            key_src = json.dumps({
                "t": teacher_id, "dtype": dtype_tag, "tpl": chat_tpl_hash, "k": top_k, "softcap": softcap,
                "t_prompt": hashlib.sha256(t_prompt_ids.numpy().tobytes()).hexdigest(),
                "s_prompt": hashlib.sha256(s_prompt_ids.numpy().tobytes()).hexdigest(),
                "resp": hashlib.sha256(resp_ids.numpy().tobytes()).hexdigest(),
            }, sort_keys=True)
            h = hashlib.sha256(key_src.encode("utf-8")).hexdigest()[:16]
            fname = f"{kind}_{r['id']}_{h}.pt"
            out_pt = cache_dir / fname

            if out_pt.exists():
                meta = torch.load(out_pt, map_location="cpu", weights_only=True)
                nll_val = float(meta.get("teacher_nll", 1.0))
            else:
                topk_idx, topk_logp, nll_val = compute_chunked_topk_and_nll(
                    teacher, t_full, len(t_prompt_ids), len(resp_ids), top_k=top_k, chunk_tokens=chunk_tokens
                )
                if len(nll_sanity_samples) < 5:
                    nll_sanity_samples.append(nll_val)
                    if len(nll_sanity_samples) == 5:
                        avg_nll = sum(nll_sanity_samples) / 5.0
                        assert 0.05 <= avg_nll <= 5.0, (
                            f"ALIGNMENT BUG SUSPECTED: 5-sample teacher NLL={avg_nll:.3f} outside [0.05, 5.0]!"
                        )
                        print(f"[ALIGNMENT SANITY OK] 5-sample mean teacher NLL = {avg_nll:.3f}", flush=True)
                tmp_pt = out_pt.with_suffix(".pt.tmp")
                torch.save({
                    "input_ids": s_full.to(torch.int32),
                    "prompt_len": int(len(s_prompt_ids)),
                    "resp_len": int(len(resp_ids)),
                    "topk_idx": topk_idx,
                    "topk_logp": topk_logp,
                    "teacher_nll": nll_val,
                    "kind": kind,
                    "case_id": r["id"],
                    "bucket": r.get("bucket", "unknown"),
                }, tmp_pt)
                os.replace(tmp_pt, out_pt)

            return {"file": fname, "case_id": r["id"], "kind": kind, "bucket": r.get("bucket", "unknown"), "teacher_nll": nll_val}

        for idx, r in enumerate(clean_rollouts, 1):
            kind = "anchor" if r.get("bucket") == "general_anchor" else "onpolicy_rollout"
            entry = cache_one(r, kind, r["content_full"])
            if entry and entry["file"] not in seen_files:
                seen_files.add(entry["file"])
                manifest.append(entry)
                prompt_nlls.setdefault(r["id"], []).append(entry["teacher_nll"])
                prompt_meta[r["id"]] = r
            if idx % 50 == 0 or idx == len(clean_rollouts):
                atomic_write_json(manifest_out_path, manifest)
                print(f"  [TEACHER CACHE] {idx}/{len(clean_rollouts)} scored", flush=True)

        if generate_self_repairs:
            eligible = [
                (sum(vals) / len(vals), pid)
                for pid, vals in prompt_nlls.items()
                if prompt_meta[pid].get("bucket") in ("parnote_core", "broad_crypto_cli")
            ]
            eligible.sort(reverse=True)
            n_repair = max(1, int(len(eligible) * self_repair_top_frac))
            repair_pids = [pid for _, pid in eligible[:n_repair]]
            print(f"[SELF-REPAIR] Generating local 31B B512 repairs for top {len(repair_pids)} highest-NLL prompts", flush=True)

            with torch.inference_mode():
                for idx, pid in enumerate(repair_pids, 1):
                    r = prompt_meta[pid]
                    t_sys = skill_buckets.get(r.get("skill_bucket", "none"), NEUTRAL_SYSTEM_PROMPT)
                    t_prompt_ids = tokenize_prompt_no_double_bos(s_tok, t_sys, r["prompt"]).unsqueeze(0).to(teacher.device)
                    # Deterministic per-prompt seed so resume reproduces identical repairs
                    p_seed = seed + int(hashlib.sha256(pid.encode("utf-8")).hexdigest()[:6], 16)
                    torch.manual_seed(p_seed)
                    torch.cuda.manual_seed_all(p_seed)
                    gen_out = teacher.generate(
                        input_ids=t_prompt_ids,
                        max_new_tokens=1024,
                        do_sample=True,
                        temperature=0.4,
                        top_p=0.95,
                        eos_token_id=stop_ids,
                        pad_token_id=turn_end_id,
                    )
                    new_tokens = gen_out[0, t_prompt_ids.shape[1]:].cpu()
                    # Cut cleanly at first stop token
                    ended_cleanly = False
                    cut_idx = len(new_tokens)
                    for pos, tid in enumerate(new_tokens.tolist()):
                        if tid in stop_ids:
                            cut_idx = pos + 1
                            ended_cleanly = True
                            break
                    if ended_cleanly and cut_idx > 1:
                        raw_repair = s_tok.decode(new_tokens[:cut_idx], skip_special_tokens=False)
                        if raw_repair.strip():
                            rep_entry = cache_one(r, "repair", raw_repair)
                            if rep_entry and rep_entry["file"] not in seen_files:
                                seen_files.add(rep_entry["file"])
                                manifest.append(rep_entry)
                    if idx % 20 == 0 or idx == len(repair_pids):
                        atomic_write_json(manifest_out_path, manifest)
                        print(f"  [SELF-REPAIR] {idx}/{len(repair_pids)} done", flush=True)
    finally:
        del teacher
        free_gpu_memory()

    atomic_write_json(manifest_out_path, manifest)
    return manifest


def precompute_anchor_ref_logprobs(
    student_id: str,
    manifest: list[dict],
    cache_dir: Path,
    top_k: int = 32,
    chunk_tokens: int = 256,
) -> None:
    """Precompute frozen-student top-K logprobs ONCE on anchor samples for fast RefKL."""
    anchors = [m for m in manifest if m["kind"] == "anchor"]
    todo = []
    for m in anchors:
        pt = cache_dir / m["file"]
        d = torch.load(pt, map_location="cpu", weights_only=True)
        if "ref_topk_idx" not in d:
            todo.append(m["file"])
    if not todo:
        print(f"[REF-KL CACHE] All {len(anchors)} anchors already have precomputed base logprobs.", flush=True)
        return

    print(f"[REF-KL CACHE] Precomputing frozen student logprobs for {len(todo)} anchors...", flush=True)
    student = load_hf_model_verified(student_id, load_4bit=False, dtype=torch.bfloat16, device_map={"": 0})
    student.eval()
    try:
        equiv_done = False
        for idx, fname in enumerate(todo, 1):
            pt = cache_dir / fname
            d = torch.load(pt, map_location="cpu", weights_only=True)
            if not equiv_done:
                assert_chunked_logits_equivalence(student, d["input_ids"])
                equiv_done = True
            r_idx, r_logp, _ = compute_chunked_topk_and_nll(
                student, d["input_ids"], int(d["prompt_len"]), int(d["resp_len"]), top_k=top_k, chunk_tokens=chunk_tokens
            )
            d["ref_topk_idx"] = r_idx
            d["ref_topk_logp"] = r_logp
            tmp = pt.with_suffix(".pt.tmp")
            torch.save(d, tmp)
            os.replace(tmp, pt)
            if idx % 50 == 0 or idx == len(todo):
                print(f"  [REF-KL CACHE] {idx}/{len(todo)} done", flush=True)
    finally:
        del student
        free_gpu_memory()


def topk_tail_kl_from_logp(
    s_logp_full: torch.Tensor,
    topk_idx: torch.Tensor,
    target_topk_logp: torch.Tensor,
    eps: float = 1e-7,
) -> torch.Tensor:
    """Exact K+1 tail-bucket forward KL(target || student); equals 0.0 when p_student == p_target."""
    s_topk_logp = torch.gather(s_logp_full, dim=-1, index=topk_idx.long())
    t_logp = target_topk_logp.float()
    t_probs = t_logp.exp()
    s_probs = s_topk_logp.exp()
    t_tail = (1.0 - t_probs.sum(dim=-1)).clamp_min(0.0)
    s_tail = (1.0 - s_probs.sum(dim=-1)).clamp_min(eps)
    kl_topk = torch.sum(t_probs * (t_logp - s_topk_logp), dim=-1)
    kl_tail = torch.where(
        t_tail > eps,
        t_tail * (t_tail.clamp_min(eps).log() - s_tail.log()),
        torch.zeros_like(t_tail),
    )
    return kl_topk + kl_tail


def cosine_lr(step: int, total_steps: int, base_lr: float, warmup_ratio: float = 0.1) -> float:
    warmup = max(1, int(total_steps * warmup_ratio))
    if step < warmup:
        return base_lr * (step + 1) / warmup
    progress = (step - warmup) / max(1, total_steps - warmup)
    return base_lr * 0.5 * (1.0 + math.cos(math.pi * min(1.0, progress)))


def train_lora_candidate(
    student_id: str,
    manifest: list[dict],
    cache_dir: Path,
    out_adapter_dir: Path,
    lora_r: int,
    lora_alpha: int,
    lr: float,
    ref_kl_w: float,
    epochs: int,
    seed: int = 42,
    grad_accum: int = 4,
    chunk_tokens: int = 256,
) -> dict:
    """Train a LoRA candidate with exact K+1 tail-bucket KL, softcap-aware chunked lm_head, and PEFT regex exclusions."""
    free_gpu_memory()
    counts_by_case = Counter(m["case_id"] for m in manifest)

    base_model = load_hf_model_verified(student_id, load_4bit=False, dtype=torch.bfloat16, device_map={"": 0})
    base_model.config.use_cache = False
    if hasattr(base_model.config, "text_config"):
        base_model.config.text_config.use_cache = False
    base_model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    base_model.enable_input_require_grads()

    lora_cfg = LoraConfig(
        r=lora_r,
        lora_alpha=lora_alpha,
        lora_dropout=0.05,
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
        # Regex string genuinely excludes nested tower submodules (list entries only match exact/suffix names!)
        exclude_modules=r".*(vision_tower|audio_tower|visual|embed_tokens_per_layer).*",
        bias="none",
        task_type="CAUSAL_LM",
    )
    model = get_peft_model(base_model, lora_cfg)
    for name, p in model.named_parameters():
        if p.requires_grad:
            low = name.lower()
            assert not any(bad in low for bad in ("vision_tower", "audio_tower", "visual", "embed_tokens_per_layer")), (
                f"Forbidden tower parameter is trainable: {name}"
            )
    model.print_trainable_parameters()

    backbone, lm_head, softcap = get_text_components(model)
    optimizer = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=0.01)
    total_opt_steps = epochs * math.ceil(len(manifest) / grad_accum)
    opt_step = 0
    loss_history = []

    try:
        for epoch in range(1, epochs + 1):
            rng = random.Random(seed * 100 + epoch)
            items = list(manifest)
            rng.shuffle(items)
            model.train()
            optimizer.zero_grad()
            ep_loss = 0.0
            n_items = len(items)

            for idx, entry in enumerate(items):
                win_start = (idx // grad_accum) * grad_accum
                cur_accum = min(grad_accum, n_items - win_start)

                d = torch.load(cache_dir / entry["file"], map_location="cpu", weights_only=True)
                input_ids = d["input_ids"].long().unsqueeze(0).to(model.device)
                prompt_len = int(d["prompt_len"])
                resp_len = int(d["resp_len"])
                topk_idx = d["topk_idx"].to(model.device)
                topk_logp = d["topk_logp"].to(model.device)
                kind = d["kind"]
                norm_w = 1.0 / max(1, counts_by_case[entry["case_id"]])

                if kind == "anchor":
                    w_t, w_ref = 0.35 * norm_w, ref_kl_w * norm_w
                    ref_idx = d["ref_topk_idx"].to(model.device)
                    ref_logp = d["ref_topk_logp"].to(model.device)
                else:
                    w_t, w_ref = 1.25 * norm_w, 0.0
                    ref_idx = ref_logp = None

                start_pos = prompt_len - 1
                sample_loss_sum = torch.tensor(0.0, device=model.device)
                hidden = backbone(input_ids=input_ids, use_cache=False).last_hidden_state[0, start_pos : start_pos + resp_len]
                for s in range(0, resp_len, chunk_tokens):
                    e = min(resp_len, s + chunk_tokens)
                    s_logp = F.log_softmax(project_logits_with_softcap(hidden[s:e], lm_head, softcap), dim=-1)
                    kl_t = topk_tail_kl_from_logp(s_logp, topk_idx[s:e], topk_logp[s:e])
                    closs = w_t * kl_t.sum()
                    if ref_idx is not None:
                        kl_r = topk_tail_kl_from_logp(s_logp, ref_idx[s:e], ref_logp[s:e])
                        closs = closs + w_ref * kl_r.sum()
                    sample_loss_sum = sample_loss_sum + closs

                loss = (sample_loss_sum / max(1, resp_len)) / cur_accum
                loss.backward()
                ep_loss += float(loss.item() * cur_accum)

                if (idx + 1) % grad_accum == 0 or (idx + 1) == n_items:
                    cur_lr = cosine_lr(opt_step, total_opt_steps, lr)
                    for pg in optimizer.param_groups:
                        pg["lr"] = cur_lr
                    torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                    optimizer.step()
                    optimizer.zero_grad()
                    opt_step += 1

            mean_ep = ep_loss / max(1, n_items)
            loss_history.append(round(mean_ep, 5))
            print(f"  [TRAIN] epoch {epoch}/{epochs} mean_loss={mean_ep:.5f}", flush=True)

        out_adapter_dir.mkdir(parents=True, exist_ok=True)
        model.save_pretrained(out_adapter_dir)
    finally:
        del model, base_model, optimizer
        free_gpu_memory()
    return {"epochs": epochs, "opt_steps": opt_step, "loss_history": loss_history}


def merge_and_quantize_gguf(
    student_id: str,
    adapter_dir: Path | None,
    llama_dir: Path,
    local_work: Path,
    out_gguf: Path | None,
    quant: str = "Q4_K_M",
    imatrix_path: Path | None = None,
    keep_fp32_gguf: Path | None = None,
    skip_quant: bool = False,
) -> Path:
    """FP32 merge on local disk (with free-disk assertion) -> convert_hf_to_gguf (--outtype f32) -> optional quantize."""
    free_gpu_memory()
    assert_free_disk_gb(local_work, 40.0)
    merge_dir = local_work / "tmp_merged_hf"
    fp32_gguf = keep_fp32_gguf or (local_work / "tmp_merged_f32.gguf")
    if merge_dir.exists():
        shutil.rmtree(merge_dir)

    tok = AutoTokenizer.from_pretrained(student_id)
    base = load_hf_model_verified(student_id, load_4bit=False, dtype=torch.float32, device_map="cpu")
    merged = PeftModel.from_pretrained(base, adapter_dir).merge_and_unload() if adapter_dir is not None else base
    merged.save_pretrained(merge_dir, safe_serialization=True)
    tok.save_pretrained(merge_dir)
    del merged, base
    gc.collect()

    subprocess.run([
        sys.executable, str(llama_dir / "convert_hf_to_gguf.py"),
        str(merge_dir), "--outfile", str(fp32_gguf), "--outtype", "f32",
    ], check=True)
    shutil.rmtree(merge_dir, ignore_errors=True)

    if skip_quant:
        return fp32_gguf

    assert out_gguf is not None
    bin_dir = llama_dir / "build/bin"
    env = os.environ.copy()
    env["LD_LIBRARY_PATH"] = f"{bin_dir}:{env.get('LD_LIBRARY_PATH', '')}"
    out_gguf.parent.mkdir(parents=True, exist_ok=True)
    q_cmd = [str(bin_dir / "llama-quantize")]
    if imatrix_path is not None and imatrix_path.exists():
        q_cmd += ["--imatrix", str(imatrix_path)]
    q_cmd += [str(fp32_gguf), str(out_gguf), quant]
    subprocess.run(q_cmd, env=env, check=True)

    if keep_fp32_gguf is None and fp32_gguf.exists():
        fp32_gguf.unlink()
    return out_gguf


def evaluate_gguf_on_split(
    llama_bin_dir: Path,
    model_gguf: Path,
    split_rows: list[dict],
    rubrics_path: Path,
    rubric_grader_dir: Path,
    seeds: list[int],
    out_jsonl: Path,
    log_path: Path,
    slots: int = 4,
    port: int = 8081,
    skill_buckets: dict[str, str] | None = None,
) -> dict:
    """Evaluate a GGUF deterministically using exact rubric_grader.grade(run, task, rubric) signature."""
    if str(rubric_grader_dir) not in sys.path:
        sys.path.insert(0, str(rubric_grader_dir))
    import rubric_grader

    rubrics = json.loads(rubrics_path.read_text(encoding="utf-8"))
    task_map = {t["id"]: t for t in rubrics["tasks"]}
    native_tools = rubrics.get("native_tools_schema") or []
    tools_by_rubric = {t["id"]: native_tools for t in rubrics["tasks"] if "tool" in t and native_tools}

    rows = collect_rollouts_parallel(
        llama_bin_dir, model_gguf, split_rows, seeds, out_jsonl, log_path=log_path,
        slots=slots, port=port, use_skill_buckets=skill_buckets, reasoning_none=False,
        tools_by_rubric=tools_by_rubric,
    )

    by_bucket: dict[str, list[float]] = {}
    crit_fails = 0
    degen_count = 0
    passes = 0
    for r in rows:
        rid = r.get("rubric_id")
        if not rid or rid not in task_map:
            continue
        verdict = rubric_grader.grade(r, task_map[rid], rubrics)
        score = float(verdict["score"])
        by_bucket.setdefault(r["bucket"], []).append(score)
        if verdict["verdict"] == "PASS":
            passes += 1
        if verdict["critical"]:
            crit_fails += 1
        if r.get("hit_budget") or r.get("finish_reason") != "stop":
            degen_count += 1

    bucket_means = {k: round(sum(v) / max(1, len(v)), 4) for k, v in by_bucket.items()}
    total_n = sum(len(v) for v in by_bucket.values())
    return {
        "total_runs": total_n,
        "pass_rate": round(passes / max(1, total_n), 4),
        "critical_fails": crit_fails,
        "degen_count": degen_count,
        "bucket_means": bucket_means,
        "parnote_core": bucket_means.get("parnote_core", 0.0),
        "broad_crypto_cli": bucket_means.get("broad_crypto_cli", 0.0),
        "general_anchor": bucket_means.get("general_anchor", 0.0),
    }
