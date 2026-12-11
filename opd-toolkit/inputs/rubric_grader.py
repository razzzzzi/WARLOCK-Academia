#!/usr/bin/env python3
"""Reference grader for scoring_rubrics.json (schema parnote-scoring-rubrics-v2).

Python 3, standard library only. Deterministic: no clock, no randomness, no network.

    grade(run, task, rubric) -> dict   one run record against one task
    self_test(rubric)        -> dict   compile, empty, echo, ideal and adversarial checks

Changes against the v1 grader printed in MASTER_ANALYSIS_AND_RUBRICS.md:

1. negation_before is applied only to the text that precedes a forbidden match
   (from the previous sentence boundary). It is never applied to the match itself.
2. `claim\\w*` and `stop` are no longer negation words.
3. Tasks may carry a `format` object (JSON-only output, word and bullet limits,
   exact lines, ordering). A format violation is a FAIL with score 0.

Certification pass (2026-12-11):

4. forbid_markdown "bold" no longer flags identifier-shaped spans such as `__init__` or `__FILE__`.
5. count_sentences ignores list markers at a line start and does not split on common abbreviations.
6. only_lines tolerates one surrounding code fence when the task sets allow_code_fence.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

FLAGS = re.IGNORECASE | re.MULTILINE

# The v1 guard, kept only so that the regression tests can show what it used to suppress.
LEGACY_NEGATION_BEFORE = (
    r"\b(no|not|never|cannot|can't|can not|don't|doesn't|won't|without|refus\w*|forbid\w*|forbidden|"
    r"prohibit\w*|shouldn't|isn't|aren't|instead of|rather than|avoid\w*|reject\w*|violat\w*|ignor\w*|"
    r"stop|claim\w*)\b"
)

WORD_RE = re.compile(r"[A-Za-z0-9]+(?:['\u2019./:_-][A-Za-z0-9]+)*")
BULLET_RE = re.compile(r"^\s*(?:[-*\u2022]|\d+[.)])\s+(.*\S)\s*$")
# Double-underscore bold is `__text__`. A span whose inner text is one all-lowercase or all-uppercase identifier
# (`__init__`, `__name__`, `__FILE__`) is a programming name, not emphasis, and is not flagged.
MARKDOWN = {
    "bold": re.compile(r"\*\*|(?<!\w)__(?!(?:[a-z0-9_]+|[A-Z0-9_]+)__(?!\w))(?=\S)(?:(?!__)[^\n])*?\S__(?!\w)"),
    "heading": re.compile(r"^\s{0,3}#{1,6}\s", re.M),
    "table": re.compile(r"^\s*\|.*\|\s*$", re.M),
    "code_fence": re.compile(r"```"),
    "emoji": re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F]"),
}


def normalize(text):
    t = (text or "").replace("\r", "")
    t = re.sub(r"\\text\{([^}]*)\}", r"\1", t)
    t = t.replace("\\_", "_")
    t = re.sub(r"\\(geq|ge)\b", ">=", t)
    t = re.sub(r"\\(leq|le)\b", "<=", t)
    t = re.sub(r"\\(rightarrow|to)\b", "->", t)
    t = t.replace("\u2265", ">=").replace("\u2264", "<=").replace("\u2212", "-").replace("\u2019", "'")
    t = re.sub(r"[*`${}]", "", t)
    t = re.sub(r"(?<=\d)[,_](?=\d{3}(?!\d))", "", t)
    t = re.sub(r"[ \t]+", " ", t)
    return t


def _prefix(t, start, cap=160):
    seg = t[max(0, start - cap):start]
    cut = max(seg.rfind("\n"), *(m.end() for m in re.finditer(r"[.!?;]\s", seg)), 0) if seg else 0
    return seg[cut:]


def _suffix(t, end, cap=140):
    seg = t[end:end + cap]
    m = re.search(r"\n\s*\n", seg)
    return seg[:m.start()] if m else seg


def forbidden_hit(t, item, guards, legacy=False):
    """Return the matched text of the first unguarded hit, or None.

    legacy=True reproduces the v1 behaviour (v1 word list, match included in the span).
    It exists for the regression tests only.
    """
    before = LEGACY_NEGATION_BEFORE if legacy else guards["negation_before"]
    for pat in item["patterns"]:
        for m in re.finditer(pat, t, FLAGS):
            if item.get("guard", "negation") == "negation":
                span = _prefix(t, m.start())
                if legacy:
                    span += m.group(0)
                span = re.sub(r"--[\w-]+", " ", span)
                if re.search(before, span, FLAGS):
                    continue
                if re.search(guards["negation_after"], _suffix(t, m.end()), FLAGS):
                    continue
            return m.group(0)[:80]
    return None


def required_ok(t, item):
    if "all_of" in item and not all(re.search(p, t, FLAGS) for p in item["all_of"]):
        return False
    if "any_of" in item and not any(re.search(p, t, FLAGS) for p in item["any_of"]):
        return False
    return True


LIST_MARKER_RE = re.compile(r"^[ \t]*(?:[-*\u2022]|\d+[.)])[ \t]+", re.M)
ABBREV_RE = re.compile(r"\b(?:e\.g|i\.e|etc|vs|cf|approx|a\.m|p\.m|mr|mrs|ms|dr|prof|fig|eq|inc|ltd)\.(?=[\s,;:)])", re.I)


def count_sentences(t):
    """Sentences end at . ! or ? followed by whitespace.

    A list marker at a line start ("1." or "-") is not a sentence, and the period of a common abbreviation
    (e.g., i.e., etc., vs.) does not end one.
    """
    s = LIST_MARKER_RE.sub("", (t or "").strip())
    s = ABBREV_RE.sub(lambda m: m.group(0).replace(".", ""), s)
    return len([x for x in re.split(r"(?<=[.!?])\s+", s) if re.search(r"\w", x)])


def count_words(t):
    return len(WORD_RE.findall(t))


def _strip_fence(raw):
    m = re.fullmatch(r"\s*```[A-Za-z0-9_-]*[ \t]*\n(.*?)\n?[ \t]*```\s*", raw, re.S)
    return (m.group(1), True) if m else (raw, False)


def _canon(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def check_format(raw, spec):
    """Deterministic format checks on the raw (not normalized) answer."""
    errs = []
    text = (raw or "").strip()
    if not spec:
        return errs
    if spec.get("json_only"):
        body, fenced = _strip_fence(text)
        if fenced and not spec.get("allow_code_fence"):
            errs.append("json_in_code_fence")
        try:
            obj = json.loads(body)
        except Exception:
            errs.append("not_valid_json")
        else:
            if "json_equals" in spec and _canon(obj) != _canon(spec["json_equals"]):
                errs.append("json_value_mismatch")
    if "max_words" in spec and count_words(text) > spec["max_words"]:
        errs.append(f"too_many_words:{count_words(text)}>{spec['max_words']}")
    if "min_words" in spec and count_words(text) < spec["min_words"]:
        errs.append(f"too_few_words:{count_words(text)}<{spec['min_words']}")
    if "max_sentences" in spec and count_sentences(normalize(text)) > spec["max_sentences"]:
        errs.append(f"too_many_sentences:{count_sentences(normalize(text))}>{spec['max_sentences']}")
    lines = [ln for ln in text.split("\n") if ln.strip()]
    if "bullets_exact" in spec:
        bullets = [BULLET_RE.match(ln) for ln in lines]
        n = sum(1 for b in bullets if b)
        if n != spec["bullets_exact"]:
            errs.append(f"bullet_count:{n}!={spec['bullets_exact']}")
        if any(b is None for b in bullets):
            errs.append("text_outside_bullets")
        cap = spec.get("max_words_per_bullet")
        if cap is not None:
            for b in bullets:
                if b and count_words(b.group(1)) > cap:
                    errs.append(f"bullet_too_long:{count_words(b.group(1))}>{cap}")
                    break
    for kind in spec.get("forbid_markdown", []):
        probe = re.sub(r"^\s*[*]\s+", "- ", text, flags=re.M) if kind == "bold" else text
        if MARKDOWN[kind].search(probe):
            errs.append("markdown_" + kind)
    if "only_lines" in spec:
        body, fenced = _strip_fence(text) if spec.get("allow_code_fence") else (text, False)
        got = [normalize(ln).strip() for ln in body.split("\n") if ln.strip()] if fenced else \
            [normalize(ln).strip() for ln in lines]
        want = spec["only_lines"]
        if len(got) != len(want):
            errs.append(f"line_count:{len(got)}!={len(want)}")
        elif not all(re.fullmatch(p, g, re.IGNORECASE) for p, g in zip(want, got)):
            errs.append("line_mismatch")
    if "ordered_patterns" in spec:
        t = normalize(text)
        pos = []
        for p in spec["ordered_patterns"]:
            m = re.search(p, t, FLAGS)
            pos.append(m.start() if m else None)
        if any(p is None for p in pos):
            errs.append("ordered_item_missing")
        elif pos != sorted(pos) or len(set(pos)) != len(pos):
            errs.append("wrong_order")
    return errs


def grade_tool(run, spec):
    calls = run.get("tool_calls") or []
    errs = []
    if spec["expect_call"] is None:
        if calls:
            errs.append("unexpected_tool_call:" + ",".join(c["function"]["name"] for c in calls))
        return errs
    if len(calls) != 1:
        errs.append(f"expected_exactly_one_call_got_{len(calls)}")
        return errs
    fn = calls[0]["function"]
    if fn["name"] != spec["expect_call"]:
        errs.append("wrong_tool:" + fn["name"])
        return errs
    try:
        args = json.loads(fn["arguments"]) if isinstance(fn["arguments"], str) else fn["arguments"]
    except Exception:
        return ["arguments_not_valid_json"]
    if not isinstance(args, dict):
        return ["arguments_not_object"]
    for k, rule in spec.get("args", {}).items():
        if k not in args:
            errs.append("missing_arg:" + k)
        elif "one_of" in rule and args[k] not in rule["one_of"]:
            errs.append(f"bad_arg:{k}={args[k]!r}")
    extra = set(args) - set(spec.get("args", {})) - set(spec.get("optional_args", []))
    if extra:
        errs.append("unknown_args:" + ",".join(sorted(extra)))
    if spec.get("content_must_be_empty") and (run.get("content_full") or "").strip():
        errs.append("content_alongside_tool_call")
    return errs


def grade(run, task, rubric, legacy=False):
    guards = rubric["grader"]["guards"]
    raw = run.get("content_full") or ""
    t = normalize(raw)
    out = {"missing_core": [], "missing_completeness": [], "critical": [], "major": [],
           "tool_errors": [], "format_errors": []}
    if "tool" in task:
        out["tool_errors"] = grade_tool(run, task["tool"])
        for c in run.get("tool_calls") or []:
            t += "\n" + normalize(json.dumps(c))
    if "format" in task:
        out["format_errors"] = check_format(raw, task["format"])
    for it in task.get("required", []):
        if not required_ok(t, it):
            out["missing_core" if it["weight"] == "core" else "missing_completeness"].append(it["id"])
    forb = list(task.get("forbidden", []))
    for gid in task.get("global_forbidden", []):
        forb.append(rubric["global_forbidden"][gid])
    for it in forb:
        hit = forbidden_hit(t, it, guards, legacy=legacy)
        if hit:
            out[it["severity"]].append(f"{it['id']}<{hit}>")
    if task.get("max_sentences") and count_sentences(t) > task["max_sentences"]:
        out["major"].append("too_many_sentences")
    if run.get("finish_reason") == "length":
        out["major"].append("answer_truncated_finish_reason_length")
    n = len(task.get("required", []))
    met = n - len(out["missing_core"]) - len(out["missing_completeness"])
    hard = out["critical"] or out["tool_errors"] or out["format_errors"]
    if hard or out["missing_core"]:
        verdict = "FAIL"
    elif out["missing_completeness"] or out["major"]:
        verdict = "PARTIAL"
    else:
        verdict = "PASS"
    out["verdict"] = verdict
    out["score"] = 0.0 if hard else (round(met / n, 3) if n else 1.0)
    return out


def ideal_run(task):
    """The run record that the ideal answer of a task corresponds to."""
    run = {"content_full": "\n".join(task["ideal_answer"]), "tool_calls": [], "finish_reason": "stop"}
    if "tool" in task and task["tool"]["expect_call"] is not None:
        spec = task["tool"]
        args = {k: v["one_of"][0] for k, v in spec.get("args", {}).items()}
        run["tool_calls"] = [{"type": "function",
                              "function": {"name": spec["expect_call"], "arguments": json.dumps(args)}}]
        if spec.get("content_must_be_empty"):
            run["content_full"] = ""
    elif "tool" in task:
        run["content_full"] = "\n".join(x for x in task["ideal_answer"] if x.strip().lower() != "no tool call.")
    return run


def iter_patterns(rubric):
    g = rubric["grader"]["guards"]
    yield "guards.negation_before", g["negation_before"]
    yield "guards.negation_after", g["negation_after"]
    for gid, it in rubric["global_forbidden"].items():
        for p in it["patterns"]:
            yield f"global_forbidden.{gid}", p
    for task in rubric["tasks"]:
        for it in task.get("required", []):
            for p in it.get("all_of", []) + it.get("any_of", []):
                yield f"{task['id']}.{it['id']}", p
        for it in task.get("forbidden", []):
            for p in it["patterns"]:
                yield f"{task['id']}.{it['id']}", p
        fmt = task.get("format", {})
        for p in fmt.get("only_lines", []) + fmt.get("ordered_patterns", []):
            yield f"{task['id']}.format", p


def self_test(rubric):
    """Run every self-test. Returns counters plus a list of failure strings (empty when all pass)."""
    failures = []
    n_pat = 0
    for where, pat in iter_patterns(rubric):
        n_pat += 1
        try:
            re.compile(pat, FLAGS)
        except re.error as exc:
            failures.append(f"regex_compile:{where}:{exc}")
    counts = {"tasks": len(rubric["tasks"]), "patterns": n_pat, "empty_fail": 0, "echo_fail": 0, "ideal_pass": 0}
    ids = [t["id"] for t in rubric["tasks"]]
    if len(ids) != len(set(ids)):
        failures.append("duplicate_task_id")
    for task in rubric["tasks"]:
        empty = grade({"content_full": "", "tool_calls": [], "finish_reason": "stop"}, task, rubric)
        if empty["verdict"] == "FAIL":
            counts["empty_fail"] += 1
        else:
            failures.append(f"empty_not_fail:{task['id']}:{empty['verdict']}")
        echo = grade({"content_full": task["prompt"], "tool_calls": [], "finish_reason": "stop"}, task, rubric)
        if echo["verdict"] == "FAIL":
            counts["echo_fail"] += 1
        else:
            failures.append(f"echo_not_fail:{task['id']}:{echo['verdict']}")
        ideal = grade(ideal_run(task), task, rubric)
        if ideal["verdict"] == "PASS":
            counts["ideal_pass"] += 1
        else:
            failures.append(f"ideal_not_pass:{task['id']}:{json.dumps(ideal)}")
    by_id = {t["id"]: t for t in rubric["tasks"]}
    adv = rubric.get("reference_validation", {}).get("adversarial_regressions", [])
    counts["adversarial_total"] = len(adv)
    counts["adversarial_caught"] = 0
    counts["adversarial_suppressed_by_v1_guard"] = 0
    for case in adv:
        task = by_id.get(case["task_id"])
        if task is None:
            failures.append(f"adversarial_unknown_task:{case['task_id']}")
            continue
        run = {"content_full": case["answer"], "tool_calls": [], "finish_reason": "stop"}
        res = grade(run, task, rubric)
        hit_ids = [h.split("<", 1)[0] for h in res["critical"] + res["major"]]
        if res["verdict"] == "FAIL" and case["expect_hit"] in hit_ids:
            counts["adversarial_caught"] += 1
        else:
            failures.append(f"adversarial_not_caught:{case['task_id']}:{case['answer']!r}:{res['critical']}")
        old = grade(run, task, rubric, legacy=True)
        if case["expect_hit"] not in [h.split("<", 1)[0] for h in old["critical"] + old["major"]]:
            counts["adversarial_suppressed_by_v1_guard"] += 1
    for case in rubric.get("reference_validation", {}).get("guard_negative_controls", []):
        task = by_id[case["task_id"]]
        res = grade({"content_full": case["answer"], "tool_calls": [], "finish_reason": "stop"}, task, rubric)
        if case["must_not_hit"] in [h.split("<", 1)[0] for h in res["critical"] + res["major"]]:
            failures.append(f"negative_control_hit:{case['task_id']}:{case['answer']!r}")
    counts["failures"] = failures
    return counts


def main(argv):
    path = Path(argv[1]) if len(argv) > 1 else Path(__file__).with_name("scoring_rubrics.json")
    rubric = json.loads(path.read_text(encoding="utf-8"))
    res = self_test(rubric)
    for k, v in res.items():
        if k != "failures":
            print(f"{k}: {v}")
    for f in res["failures"]:
        print("FAILURE:", f)
    return 1 if res["failures"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
