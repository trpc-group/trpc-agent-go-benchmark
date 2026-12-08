#!/usr/bin/env python3
"""Build a unified benchmark scorecard and a self-contained HTML report.

Inputs are pipeline ZIP files, or the extracted ``*-final.zip`` / ``go-benchmarks-report.zip`` /
``gaia.zip`` artifacts of one pipeline build, laid out as::

    <results-dir>/<zip-stem>/<files inside the zip>

Optionally a ``scorecard.json`` from the previous build is used for deltas.

Requires only the Python standard library and stays compatible with
Python 3.6 (tlinux3_ci system python).
"""

import argparse
import html
import json
import math
import re
import zipfile
import zlib
import sys
from pathlib import Path

SECTIONS = [
    ("框架机制", [
        ("tool_use", "工具发现、激活与执行"),
        ("rag", "知识检索与有据回答"),
        ("memory", "跨会话记忆与召回"),
        ("context", "上下文压缩与信息保留"),
        ("skill_evolution", "跨任务技能学习与复用"),
    ]),
    ("端到端任务", [
        ("agent_task", "多轮业务任务执行"),
        ("reasoning", "开放式助手任务"),
    ]),
]

LOCOMO_CATEGORY = {
    "single_hop": "单跳",
    "multi_hop": "多跳",
    "temporal": "时间推理",
    "open_domain": "开放域",
    "adversarial": "对抗",
}
RAGAS_LABEL = {
    "faithfulness": "忠实度",
    "answer_relevancy": "答案相关性",
    "context_precision": "上下文精确率",
    "context_recall": "上下文召回率",
    "answer_correctness": "答案正确性",
}
LME_MODE = {
    "long_context": "全量上下文",
    "summary": "摘要",
    "summary_ondemand": "按需摘要",
}
SMALL_SAMPLE = 30


# --------------------------------------------------------------------------
# Collection
# --------------------------------------------------------------------------


class Collector(object):
    def __init__(self, results_dir, source=None, ignore_input=False):
        self.root = Path(results_dir)
        self.source = source
        self.ignore_input = ignore_input
        self.active = False
        self.case_outcomes = {}
        self.shard_issues = []
        self.failure_details = {}
        self.available_shards = None
        self.benchmarks = []
        self.metrics = []

    def load(self, stem, rel):
        self.active = stem == self.source
        if not self.active or self.ignore_input:
            return None
        archive = self.root / (stem + ".zip")
        if archive.is_file():
            with zipfile.ZipFile(str(archive)) as zf:
                if zf.getinfo(rel).file_size > 8 * 1024 * 1024:
                    raise ValueError("summary exceeds 8 MiB")
                raw = zf.read(rel).decode("utf-8-sig")
        else:
            path = self.root / stem / rel
            if not path.is_file():
                return None
            raw = path.read_text(encoding="utf-8-sig")
        data = json.loads(raw)
        if not isinstance(data, dict) or not data:
            raise ValueError("expected a non-empty summary object")
        details = data.get("failure_details")
        if isinstance(details, dict):
            self.failure_details = {key: [r for r in rows if isinstance(r, dict) and
                                          isinstance(r.get("id"), str) and isinstance(r.get("variant"), str)]
                                    for key, rows in details.items() if key in CASE_SERIES and isinstance(rows, list)}
        raw_cases = data.get("case_outcomes")
        if isinstance(raw_cases, dict):
            self.case_outcomes = {key: rows for key, rows in raw_cases.items()
                                  if key in CASE_SERIES and isinstance(rows, list)}
        if stem.endswith("-final"):
            shards = data.get("shards") or {}
            if "available" in shards:
                self.available_shards = sorted(shards["available"])
            for key, label in (("missing", "未下载"), ("invalid", "结果无效")):
                if shards.get(key):
                    self.shard_issues.append(label + "：" + "、".join(shards[key]))
            if data.get("status") == "missing":
                return None
        return data

    def bench(self, bid, label, capability, status, n=None, coverage=None, issues=None, note=None, counts=None):
        if not self.active:
            return
        counts = counts or []
        if any(c["graded_count"] is not None and c["run_count"] is not None and c["graded_count"] < c["run_count"]
               for c in counts):
            scoring_status = "partial"
        elif counts and all(c["graded_count"] is not None and c["graded_count"] == c["run_count"] for c in counts):
            scoring_status = "complete"
        else:
            scoring_status = "unknown"
        self.benchmarks.append({
            "id": bid,
            "label": label,
            "capability": capability,
            "status": status,
            "n": n,
            "coverage": coverage,
            "counts": counts,
            "scoring_status": scoring_status,
            "available_shards": self.available_shards,
            "issues": (issues or []) + self.shard_issues,
            "note": note,
        })

    def score(self, bid, key, label, value, scale, group, headline=False, n=None, unit=None, passed=None, metric_shards=None):
        """Keep native metrics; express rates intended for display as percentages."""
        if value is None or not math.isfinite(float(value)):
            return
        self.metrics.append({
            "id": "%s.%s" % (bid, key),
            "bench": bid,
            "kind": "score",
            "label": label,
            "group": group,
            "value": float(value) * 100 / scale if unit == "%" else float(value),
            "scale": 100 if unit == "%" else scale,
            "unit": unit or ("0–1" if scale == 1 else "分"),
            "passed": passed,
            "metric_shards": metric_shards,
            "higher_is_better": True,
            "headline": headline,
            "n": n,
        })

    def eff(self, bid, key, label, value, unit, higher_is_better):
        """Record an efficiency/cost metric kept in its raw unit."""
        if value is None or not math.isfinite(float(value)):
            return
        self.metrics.append({
            "id": "%s.%s" % (bid, key),
            "bench": bid,
            "kind": "efficiency",
            "label": label,
            "group": None,
            "value": float(value),
            "unit": unit,
            "higher_is_better": higher_is_better,
            "headline": False,
            "n": None,
        })


def sample_counts(ran, graded, unit, expected=None, group=""):
    return {"run_count": ran, "graded_count": graded, "expected_count": expected, "unit": unit, "group": group}


def outcome_counts(collector, keys, unit, ran=None, expected=None, group=""):
    # False is a valid verdict. Missing or ambiguous verdicts cannot establish a score.
    groups = [index_case_rows(collector.case_outcomes[k]) for k in keys if k in collector.case_outcomes]
    observed = sum(len(g) for g in groups)
    if ran is None and groups:
        ran = observed
    graded = None
    if len(groups) == len(keys) and observed == ran:
        graded = sum(type(v) is bool for g in groups for v in g.values())
    return sample_counts(ran, graded, unit, expected, group)


def coverage_status(ok):
    return "ok" if ok else "partial"


def diagnostic_rows(rows, id_key, group_key, fields):
    """Keep only diagnostics that can be joined to a case, and typed optional fields."""
    if not isinstance(rows, list):
        return []
    valid = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get(id_key), str) or not row[id_key].strip():
            continue
        if not isinstance(row.get(group_key), str):
            continue
        entry = {id_key: row[id_key], group_key: row[group_key]}
        entry.update((key, row[key]) for key, kind in fields if isinstance(row.get(key), kind))
        valid.append(entry)
    return valid


def collect_go(c):
    data = c.load("go-benchmarks-report", "summary.json")
    benches = (data or {}).get("benchmarks") or {}

    ts = benches.get("toolsearch") or {}
    modes = ts.get("modes") or {}
    if modes:
        total = 0
        for mode in ("none", "keyword", "embedding", "dispatch"):
            m = modes.get(mode)
            if not m:
                continue
            total += int(m.get("total") or 0)
            if not m.get("total"):
                continue
            c.score("toolsearch", "mode_" + mode, mode + " 通过率", m.get("score"), 1,
                    "工具调用轨迹", headline=True, n=m.get("total"), unit="%", passed=m.get("passed"))
        issues = []
        if len(modes) < 4:
            issues.append("只拿到 %d/4 个模式" % len(modes))
        status = coverage_status(all((modes.get(k) or {}).get("total") for k in ("none", "keyword", "embedding", "dispatch")))
        c.bench("toolsearch", "ToolSearch", "tool_use", status,
                n=total, coverage="%d/4 模式" % len(modes), issues=issues,
                counts=[outcome_counts(c, ["toolsearch.mode_" + k for k in modes], "次", total)])
    else:
        c.bench("toolsearch", "ToolSearch", "tool_use", "missing")

    ab = benches.get("activationbench") or {}
    if ab and ab.get("status") != "missing":
        c.score("activationbench", "static", "静态全量挂载", ab.get("static_pass_rate"), 1, "ActivationBench 通过率", headline=True, unit="%")
        c.score("activationbench", "dynamic", "动态按需激活", ab.get("dynamic_pass_rate"), 1,
                "ActivationBench 通过率", headline=True, n=ab.get("tasks"), unit="%")
        c.eff("activationbench", "dynamic_tokens", "ActivationBench 动态激活 token", ab.get("dynamic_tokens"), "tokens", False)
        c.eff("activationbench", "static_tokens", "ActivationBench 静态挂载 token", ab.get("static_tokens"), "tokens", False)
        c.bench("activationbench", "ActivationBench", "tool_use", coverage_status(ab.get("static_pass_rate") is not None and ab.get("dynamic_pass_rate") is not None), n=ab.get("tasks"),
                coverage="%s 题 × %s 轮" % (ab.get("tasks"), ab.get("runs")),
                counts=[outcome_counts(c, ["activationbench." + k], "次", group=label)
                        for k, label in (("static", "静态"), ("dynamic", "动态"))])
    else:
        c.bench("activationbench", "ActivationBench", "tool_use", "missing")

    an = benches.get("anthropic_skills") or {}
    if an:
        issues = []
        if an.get("tool_suite") != "passed":
            issues.append("tool suite 未通过")
        execution = an.get("agent_execution")
        if execution == "error":
            issues.append("Agent 评测执行异常")
        elif an.get("agent_suite") == "failed":
            issues.append("Agent 套件未全过")
        elif an.get("agent_suite") != "passed":
            issues.append("Agent 套件缺少结果")
        for key, label in (("tool_suite", "tool suite"), ("agent_execution", "Agent 执行状态"),
                           ("agent_suite", "Agent 套件结论")):
            state = an.get(key)
            if state:
                c.metrics.append({"id": "anthropic_skills." + key, "bench": "anthropic_skills",
                                  "kind": "state", "label": label, "unit": "状态",
                                  "value": state, "headline": True})
        choice = an.get("tool_choice") or {}
        notes = ["%s × %s" % (k, choice[k]) for k in ("skill_run", "workspace_exec", "other") if k in choice]
        notes = ["工具选择：" + "、".join(notes)] if notes else []
        case_rows = index_case_rows(c.case_outcomes.get("anthropic_skills.agent_suite", []))
        if case_rows and all(v is not None for v in case_rows.values()) and execution != "error":
            total = len(case_rows)
            passed = sum(case_rows.values())
            c.score("anthropic_skills", "agent_pass_rate", "Agent 用例通过率", passed / total,
                    1, "Agent", headline=True, n=total, passed=passed, unit="%")
        complete = an.get("tool_suite") == "passed" and (execution == "completed" or
                   (execution is None and an.get("agent_suite") == "passed"))
        c.bench("anthropic_skills", "Anthropic Skills", "tool_use", "ok" if complete else "failed",
                coverage="2 个套件", issues=issues,
                note=" · ".join(notes) if notes else None,
                counts=[outcome_counts(c, ["anthropic_skills.agent_suite"], "题", group="Agent")])
        if an.get("agent_case_failures"):
            c.benchmarks[-1]["case_failures"] = diagnostic_rows(
                an["agent_case_failures"], "name", "group", (("failure_type", str), ("reason", str)))
    else:
        c.bench("anthropic_skills", "Anthropic Skills", "tool_use", "missing")


def collect_tau(c):
    for stem, bid, label in (
        ("tau-final", "tau-retail", "τ² 零售"),
        ("tau-airline-final", "tau-airline", "τ² 航空"),
        ("tau-telecom-final", "tau-telecom", "τ² 电信"),
    ):
        d = c.load(stem, "summary.json")
        if not d:
            c.bench(bid, label, "agent_task", "missing")
            continue
        n = d.get("simulations")
        valid = d.get("valid_simulations")
        c.score(bid, "avg_reward", label + " 平均奖励", d.get("avg_reward"), 1, "τ² 各领域平均奖励", headline=True, n=valid)
        c.score(bid, "pass_hat_1", label + " pass^1", d.get("pass_hat_1"), 1, "τ² 各领域 pass^1", n=n)
        issues = []
        if d.get("missing_tasks"):
            issues.append("缺失 task %d 个" % len(d["missing_tasks"]))
        if d.get("termination_error"):
            issues.append("模拟报错 %d 次" % d["termination_error"])
        if d.get("infra_error_count"):
            issues.append("基础设施错误 %d 次" % d["infra_error_count"])
        c.bench(bid, label, "agent_task", coverage_status(d.get("coverage_ok")), n=n,
                coverage="%s/%s 次模拟" % (d.get("simulations"), d.get("expected_simulations")), issues=issues,
                counts=[sample_counts(n, valid, "次", d.get("expected_simulations"))])
        c.benchmarks[-1]["error_count"] = d.get("error_count")
        c.benchmarks[-1]["valid_simulations"] = valid


def collect_knowledge(c):
    for stem, bid, label in (
        ("knowledge-final", "knowledge-en", "RGB 英文"),
        ("knowledge-zh-final", "knowledge-zh", "RGB 中文"),
    ):
        d = c.load(stem, "summary.json")
        if not d:
            c.bench(bid, label, "rag", "missing")
            continue
        metrics = d.get("metrics") or {}
        n = d.get("samples")
        shard_counts = d.get("metric_shards", {})
        incomplete = [key for key, counts in sorted(shard_counts.items()) if sum(counts.values()) < n]
        for key, value in sorted(metrics.items()):
            group = "检索质量" if key in ("context_precision", "context_recall") else "回答质量"
            c.score(bid, key, RAGAS_LABEL.get(key, key), value, 1, group,
                    headline=key in ("faithfulness", "context_recall", "answer_correctness"),
                    n=sum(shard_counts[key].values()) if key in shard_counts else None,
                    metric_shards=shard_counts.get(key))
        issues = ["%s：上报该指标的分片覆盖 %s/%s 条 QA" %
                  (RAGAS_LABEL.get(key, key), sum(shard_counts[key].values()), n) for key in incomplete]
        if d.get("errors"):
            issues.append("评估报错 %d 条" % d["errors"])
        c.bench(bid, label, "rag", coverage_status(d.get("coverage_ok") and bool(metrics) and not d.get("errors") and not incomplete), n=n,
                coverage="%s/%s QA" % (n, d.get("expected_samples")), issues=issues,
                counts=[sample_counts(n, None, "题", d.get("expected_samples"))],
                note="制品只提供分片级 RAGAS 均值，未记录逐题有效评分数。")


def collect_memory(c):
    d = c.load("memory-final", "summary.json")
    if not d:
        c.bench("memory-locomo", "LoCoMo", "memory", "missing")
        return
    n = d.get("questions")
    c.score("memory-locomo", "f1", "LoCoMo 总体 F1", d.get("f1"), 1, "LoCoMo 总体", headline=True, n=n)
    c.score("memory-locomo", "bleu", "总体 BLEU（Go 版输出）", d.get("bleu"), 1, "LoCoMo 总体")
    for cat, value in sorted((d.get("by_category") or {}).items()):
        c.score("memory-locomo", "f1_" + cat, LOCOMO_CATEGORY.get(cat, cat), value.get("f1"), 1,
                "LoCoMo 按题型 F1", n=value.get("count"))
    c.bench("memory-locomo", "LoCoMo", "memory", coverage_status(d.get("coverage_ok")), n=n,
            coverage="%s/%s 题" % (n, d.get("expected_questions")),
            counts=[sample_counts(n, d.get("graded_questions"), "题", d.get("expected_questions"))],
            note="空回答 %d 题" % d["empty_answers"] if d.get("empty_answers") is not None else None)


def collect_summary(c):
    d = c.load("summary-final", "summary.json")
    if not d:
        c.bench("summary-mtbench", "MT-Bench-101 摘要", "context", "missing")
    else:
        n = d.get("cases")
        c.score("summary-mtbench", "overall", "综合分", d.get("overall_score"), 1, "MT-Bench-101 摘要质量", headline=True, n=n)
        c.score("summary-mtbench", "consistency", "一致性", d.get("avg_consistency"), 1, "MT-Bench-101 摘要质量")
        c.score("summary-mtbench", "retention", "信息保留率", d.get("avg_retention"), 1, "MT-Bench-101 摘要质量")
        c.eff("summary-mtbench", "token_savings", "MT-Bench-101 总 token 节省", d.get("avg_token_savings"), "%", True)
        c.eff("summary-mtbench", "prompt_savings", "MT-Bench-101 prompt token 节省", d.get("avg_prompt_savings"), "%", True)
        coverage = "%s/%s 题" % (n, d.get("expected_cases"))
        if d.get("missing_cases"):
            coverage += "，缺 %d 题" % d["missing_cases"]
        c.bench("summary-mtbench", "MT-Bench-101 摘要", "context", coverage_status(d.get("coverage_ok")), n=n,
                coverage=coverage, counts=[sample_counts(d.get("run_cases"), n, "题", d.get("expected_cases"))])

    for suffix, label in (("lme", "LongMemEval"), ("qmsum", "QMSum")):
        bid = "summary-" + suffix
        d = c.load(bid + "-final", "summary.json")
        if not d:
            c.bench(bid, label, "context", "missing")
            continue
        for mode, mode_label in LME_MODE.items():
            agg = d.get(mode) or {}
            c.score(bid, "f1_" + mode, mode_label + " F1", agg.get("avg_f1"), 1,
                    label + " 模式对比", headline=(mode == "summary"), n=agg.get("count"))
            for key, name in (("llm_score", "语义评分"), ("rouge_1", "ROUGE-1"), ("rouge_2", "ROUGE-2"), ("rouge_l", "ROUGE-L")):
                c.score(bid, key + "_" + mode, mode_label + " " + name, agg.get("avg_" + key), 1, label + " 模式对比")
            c.eff(bid, "tokens_" + mode, label + " " + mode_label + " 平均 token",
                  agg.get("avg_total_tokens"), "tokens", False)
        c.eff(bid, "prompt_savings", label + " 摘要 prompt 节省",
              (d.get("summary") or {}).get("prompt_savings_vs_long"), "%", True)
        coverage = "%s/%s 题" % (d.get("cases"), d.get("expected_cases"))
        if suffix == "qmsum":
            coverage += " · %s/%s 场会议" % (d.get("meetings"), d.get("expected_meetings"))
        issues = ["case 报错 %d 次" % d["errors"]] if d.get("errors") else []
        c.bench(bid, label, "context", coverage_status(d.get("coverage_ok") and not issues and (d.get("summary") or {}).get("avg_f1") is not None),
                n=d.get("cases"), coverage=coverage, issues=issues,
                counts=[sample_counts(d.get("cases"), d.get("graded_summary_cases"), "题", d.get("expected_cases"))])


SKILLCRAFT_ARMS = (("baseline", "基线组"), ("evolution", "进化组"))
SKILLCRAFT_COUNTS = ("passed_tasks", "graded_tasks", "ungraded_tasks", "agent_error_count",
                    "eval_error_count", "clean_graded_tasks")


def collect_skillcraft(c):
    d = c.load("skillcraft-final", "summary.json")
    if not d:
        c.bench("skillcraft", "SkillCraft", "skill_evolution", "missing")
        return
    n = d.get("evolution_tasks")
    c.score("skillcraft", "baseline_score", "基线组得分", d.get("baseline_score"), 100, "SkillCraft 得分")
    c.score("skillcraft", "evolution_score", "进化组得分", d.get("evolution_score"), 100, "SkillCraft 得分",
            n=n)
    c.score("skillcraft", "baseline_pass", "基线组通过率", d.get("baseline_pass_rate"), 100, "SkillCraft 通过率", unit="%")
    c.score("skillcraft", "evolution_pass", "进化组通过率", d.get("evolution_pass_rate"), 100, "SkillCraft 通过率", unit="%")
    gain = d.get("pass_rate_delta")
    if gain is None and d.get("evolution_pass_rate") is not None and d.get("baseline_pass_rate") is not None:
        gain = d["evolution_pass_rate"] - d["baseline_pass_rate"]
    c.score("skillcraft", "pass_gain", "进化组 − 基线组通过率", gain, 100, "组内增益",
            headline=True, unit="百分点", n=n)
    counts = {}
    raw_counts = d.get("arm_counts")
    diagnostics = {}
    raw_diagnostics = d.get("case_diagnostics")
    incomplete = []
    for arm, _ in SKILLCRAFT_ARMS:
        totals = raw_counts.get(arm) if isinstance(raw_counts, dict) else None
        if isinstance(totals, dict):
            counts[arm] = {key: totals[key] for key in SKILLCRAFT_COUNTS
                           if type(totals.get(key)) is int and totals[key] >= 0}
        rows = raw_diagnostics.get(arm) if isinstance(raw_diagnostics, dict) else None
        if isinstance(rows, list):
            diagnostics[arm] = diagnostic_rows(rows, "task", "variant", (("execution_issue", str), ("eval_error", bool)))
            if len(diagnostics[arm]) != len(rows):
                incomplete.append(arm)
    c.bench("skillcraft", "SkillCraft", "skill_evolution", coverage_status(d.get("coverage_ok")), n=n,
            coverage="%s/%s 题" % (n, d.get("expected_tasks")),
            counts=[sample_counts(d.get(arm + "_tasks"), counts.get(arm, {}).get("graded_tasks"),
                                  "题", d.get("expected_tasks"), label)
                    for arm, label in SKILLCRAFT_ARMS])

    bench = c.benchmarks[-1]
    bench.update(arm_counts=counts, case_diagnostics=diagnostics)
    if incomplete:
        bench["incomplete_case_diagnostics"] = incomplete
    if any(total.get("ungraded_tasks") for total in counts.values()):
        bench["issues"].append("部分用例缺少验收判定")


def collect_gaia(c):
    d = c.load("gaia", "gaia/report.json")
    if not d or d.get("status") == "missing":
        c.bench("gaia", "GAIA", "reasoning", "missing")
        return
    n = d.get("total")
    c.score("gaia", "accuracy", "GAIA 准确率", d.get("accuracy"), 100, "GAIA", headline=True, n=n, unit="%", passed=d.get("passed"))
    c.eff("gaia", "avg_tokens", "GAIA 平均 token", d.get("avg_tokens"), "tokens", False)
    c.eff("gaia", "avg_time", "GAIA 平均耗时", (d.get("avg_time_ms") or 0) / 1000.0 or None, "s", False)
    issues = []
    if d.get("timed_out"):
        issues.append("超时 %d 题" % d["timed_out"])
    c.bench("gaia", "GAIA", "reasoning", coverage_status(n and d.get("accuracy") is not None and not issues), n=n,
            coverage="%s 题（%s）" % (n, d.get("dataset") or "-"), issues=issues,
            counts=[sample_counts(n, d.get("graded_cases"), "题")])


SOURCES = {
    collect_go: ("go-benchmarks-report",),
    collect_tau: ("tau-final", "tau-airline-final", "tau-telecom-final"),
    collect_knowledge: ("knowledge-final", "knowledge-zh-final"),
    collect_memory: ("memory-final",),
    collect_summary: ("summary-final", "summary-lme-final", "summary-qmsum-final"),
    collect_skillcraft: ("skillcraft-final",),
    collect_gaia: ("gaia",),
}


# These keys define one vote per benchmark. Supporting metrics, efficiency
# measures and suite states are kept in the details and never change that vote.
RAG_PRIMARY = ("faithfulness", "answer_correctness", "context_recall")
PRIMARY_METRICS = {
    "toolsearch": ("mode_none", "mode_keyword", "mode_embedding", "mode_dispatch"),
    "activationbench": ("static", "dynamic"),
    "anthropic_skills": ("agent_pass_rate",),
    "knowledge-en": RAG_PRIMARY,
    "knowledge-zh": RAG_PRIMARY,
    "memory-locomo": ("f1",),
    "summary-mtbench": ("overall",),
    "summary-lme": ("f1_summary",),
    "summary-qmsum": ("f1_summary",),
    "skillcraft": ("pass_gain",),
    "tau-retail": ("avg_reward",),
    "tau-airline": ("avg_reward",),
    "tau-telecom": ("avg_reward",),
    "gaia": ("accuracy",),
}


# Keys match scorecard metric IDs. The optional revision identifies the underlying task set.
CASE_SERIES = {
    **{"toolsearch.mode_" + m: ("ToolSearch", m, None)
       for m in ("none", "keyword", "embedding", "dispatch")},
    "anthropic_skills.agent_suite": ("Anthropic Skills", "Agent 用例", None),
    "activationbench.static": ("ActivationBench", "静态全量挂载", None),
    "activationbench.dynamic": ("ActivationBench", "动态按需激活", None),
    **{bid + ".pass_hat_1": ("τ² " + domain, "pass^1", "tau2_commit")
       for bid, domain in (("tau-retail", "零售"), ("tau-airline", "航空"), ("tau-telecom", "电信"))},
    "skillcraft.baseline_pass": ("SkillCraft", "基线组", "skillcraft_commit"),
    "skillcraft.evolution_pass": ("SkillCraft", "进化组", "skillcraft_commit"),
    "gaia.accuracy": ("GAIA", "准确率", "gaia_commit"),
}


def index_case_rows(rows):
    # Identical IDs from multiple observations cannot be paired unambiguously.
    indexed = {}
    for row in rows:
        if not isinstance(row, list) or len(row) != 3:
            continue
        cid, variant, outcome = row
        if not isinstance(cid, str) or not cid.strip() or not isinstance(variant, str):
            continue
        key = (cid, variant)
        indexed[key] = outcome if key not in indexed and type(outcome) is bool else None
    return indexed


def recover_legacy_cases(previous, folder):
    """Read detail retained in older Go and GAIA artifacts from the baseline build."""
    outcomes = {}
    for filename in ("go-benchmarks-report.zip", "gaia.zip"):
        path = folder / filename
        if not path.is_file():
            continue
        try:
            with zipfile.ZipFile(str(path)) as archive:
                for entry in archive.infolist():
                    name = entry.filename
                    tool = name.startswith("toolsearch/") and name.endswith("summary.json")
                    if not (tool or name in ("activationbench/report.json", "gaia/summary.json")):
                        continue
                    if entry.file_size > 128 * 1024 * 1024:
                        continue
                    data = json.loads(archive.read(entry).decode("utf-8-sig"))
                    if tool:
                        mode = (data.get("config") or {}).get("mode") or Path(name).parent.name
                        key = "toolsearch.mode_" + mode
                        rows = outcomes.setdefault(key, [])
                        for c in data.get("cases") or []:
                            status = {"passed": True, "failed": False}.get(c.get("overallStatus"))
                            rows.append([c.get("evalCaseId"), "", status])
                    elif name == "activationbench/report.json":
                        for c in data.get("results") or []:
                            mode = {"static-all": "static", "dynamic-activation": "dynamic"}.get(c.get("mode"))
                            rep = c.get("repetition", 0)
                            if mode and type(rep) is int:
                                rows = outcomes.setdefault("activationbench." + mode, [])
                                rows.append([c.get("task_id"), "repetition %d" % rep,
                                             None if c.get("error") else c.get("passed")])
                    else:
                        previous["run"]["gaia_commit"] = (data.get("run") or {}).get("benchmark_commit")
                        rows = outcomes.setdefault("gaia.accuracy", [])
                        for c in data.get("results") or []:
                            attempt = c.get("attempt", 1)
                            if type(attempt) is int:
                                rows.append([c.get("task_id"), "attempt %d" % attempt,
                                             None if c.get("timed_out") or c.get("error") else c.get("passed")])
        except (OSError, TypeError, AttributeError, ValueError, KeyError, RuntimeError,
                EOFError, zipfile.BadZipFile, zlib.error) as error:
            print("Skipping historical case detail in %s: %s" % (filename, error), file=sys.stderr)
    previous["case_outcomes"] = outcomes


def compare_cases(current, previous, meta):
    if previous is None:
        return {"status": "no_baseline", "groups": {}}
    baseline = previous.get("case_outcomes")
    if not isinstance(baseline, dict) or not baseline:
        return {"status": "legacy", "groups": {}}
    groups = {}
    for metric, (_, _, revision) in CASE_SERIES.items():
        old_rows = baseline.get(metric)
        new_rows = current.get(metric)
        if not isinstance(old_rows, list) and new_rows is None:
            continue
        if not isinstance(old_rows, list) or new_rows is None:
            groups[metric] = {"status": "no_previous_cases" if new_rows is not None else "no_current_cases"}
            continue
        if revision and (not meta.get(revision) or meta[revision] != previous["run"].get(revision)):
            groups[metric] = {"status": "revision"}
            continue
        old = index_case_rows(old_rows if isinstance(old_rows, list) else [])
        new = index_case_rows(new_rows or [])
        pairs = sorted(k for k in old.keys() & new.keys()
                       if old[k] is not None and new[k] is not None)
        groups[metric] = {
            "status": "compared", "matched": len(pairs),
            "coverage_mismatch": (old.keys() != new.keys() or
                                  any((old[k] is None) != (new[k] is None) for k in old.keys() & new.keys())),
            "excluded": len(old.keys() | new.keys()) - len(pairs),
            "new_pass": [k for k in pairs if not old[k] and new[k]],
            "new_fail": [k for k in pairs if old[k] and not new[k]],
        }
    return {"status": "compared", "groups": groups}


def case_series_for_score(mid):
    if mid == "anthropic_skills.agent_pass_rate":
        return ["anthropic_skills.agent_suite"]
    if mid.endswith(".avg_reward") and mid.startswith("tau-"):
        return [mid.split(".")[0] + ".pass_hat_1"]
    if mid == "skillcraft.pass_gain":
        return ["skillcraft.baseline_pass", "skillcraft.evolution_pass"]
    if mid in ("skillcraft.baseline_score", "skillcraft.evolution_score"):
        return [mid.replace("_score", "_pass")]
    return [mid]


def coverage_mismatch(metric, old, bench, prev_bench, case_groups):
    if any(case_groups.get(key, {}).get("coverage_mismatch") for key in case_series_for_score(metric["id"])):
        return True
    # Older scorecards retain shard failures and execution errors as issue strings.
    def execution_issues(b):
        prefixes = ("未下载：", "结果无效：", "基础设施错误", "模拟报错", "评估报错", "case 报错",
                    "超时", "缺失 task", "Agent 评测执行异常")
        return sorted(issue for issue in b.get("issues", []) if issue.startswith(prefixes))

    if execution_issues(bench) != execution_issues(prev_bench):
        return True
    for field in ("available_shards", "coverage", "n"):
        left, right = bench.get(field), prev_bench.get(field)
        if left is not None and right is not None and left != right:
            return True
    # A Knowledge bench can be partial because a different RAGAS metric is absent.
    # Compare its individual reporting shards below.
    if bench["capability"] != "rag" and bench["status"] != prev_bench.get("status"):
        return True
    left, right = metric.get("metric_shards"), old.get("metric_shards")
    if left is not None and right is not None:
        return left != right
    n, prior_n = metric.get("n"), old.get("n")
    if metric["id"].endswith(".avg_reward") and "valid_simulations" not in prev_bench:
        # Legacy n counts all runs. Case, shard and error comparisons above still apply.
        prior_n = None
    if bench["capability"] == "rag":
        # Legacy Knowledge summaries only carry the sample count of the whole bench.
        n = bench.get("n") if n is None else n
        prior_n = prev_bench.get("n") if prior_n is None else prior_n
    return n is not None and prior_n is not None and n != prior_n


def comparison_reason(metric, old, bench, prev_bench, case_groups, run, prior_run):
    for key in case_series_for_score(metric["id"]):
        revision = CASE_SERIES.get(key, (None, None, None))[2]
        if revision and (run.get(revision) != prior_run.get(revision) or
                         case_groups.get(key, {}).get("status") == "revision"):
            return "数据版本不同或未知"
    if any(old.get(k, metric.get(k)) != metric.get(k) for k in ("kind", "scale", "unit", "higher_is_better")):
        return "指标口径不同"
    if coverage_mismatch(metric, old, bench, prev_bench, case_groups):
        return "覆盖不同"
    return None


def benchmark_change(bench, metrics, previous_run):
    bid = bench["id"]
    keys = [bid + "." + suffix for suffix in PRIMARY_METRICS.get(bid, ())]
    primary = [metrics.get(key, {}) for key in keys]
    reason = None
    delta = None
    if bench["status"] in ("missing", "failed"):
        reason = "本次缺失" if bench["status"] == "missing" else "本次执行失败"
    elif previous_run is None:
        reason = "无基线"
    elif bench.get("prev_status") in (None, "missing", "failed"):
        reason = "基线缺失" if bench.get("prev_status") != "failed" else "基线执行失败"
    elif not primary:
        reason = "未配置主指标"
    else:
        reason = next((m["comparison_reason"] for m in primary if m.get("comparison_reason")), None)
        if not reason and any(m.get("value") is None for m in primary):
            reason = "本次缺少主指标"
        if not reason and any(m.get("prev") is None for m in primary):
            reason = "基线缺少主指标"
        if not reason:
            changes = [100 * m["delta"] / m["scale"] * (1 if m["higher_is_better"] else -1) for m in primary]
            delta = round(sum(changes) / len(changes), 10)
    return {"id": bid, "label": bench["label"], "metrics": keys, "delta": delta, "reason": reason}


def dimension_changes(card):
    metrics = metric_lookup(card)
    dimensions = []
    for section, capabilities in SECTIONS:
        for cid, label in capabilities:
            benches = [benchmark_change(b, metrics, card["previous_run"]) for b in card["benchmarks"]
                       if b["capability"] == cid]
            changes = [b["delta"] for b in benches if b["delta"] is not None]
            delta = round(sum(changes) / len(changes), 10) if changes and len(changes) == len(benches) else None
            dimensions.append({"section": section, "id": cid, "label": label, "benchmarks": benches,
                               "comparable": len(changes), "delta": delta})
    return dimensions


def build_scorecard(results_dir, previous, meta, threshold):
    c = Collector(results_dir)
    for collect, stems in SOURCES.items():
        for stem in stems:
            part = Collector(results_dir, stem)
            try:
                collect(part)
            except (OSError, ValueError, KeyError, TypeError, AttributeError,
                    OverflowError, RuntimeError, EOFError, zipfile.BadZipFile, zlib.error) as error:
                print("Cannot read %s.zip: %s" % (stem, error), file=sys.stderr)
                # Reuse the collector's own missing rows for this source only.
                part = Collector(results_dir, stem, ignore_input=True)
                collect(part)
                for bench in part.benchmarks:
                    bench.update(status="failed", issues=[stem + ".zip 的结果格式无效"])
            for bench in part.benchmarks:
                bench["failure_details"] = {key: rows for key, rows in part.failure_details.items()
                                            if key.split(".")[0] == bench["id"]}
            c.benchmarks.extend(part.benchmarks)
            c.metrics.extend(part.metrics)
            c.case_outcomes.update(part.case_outcomes)
    prev_metrics = metric_lookup(previous or {"metrics": []})
    prev_benches = bench_lookup(previous or {"benchmarks": []})
    for b in c.benchmarks:
        b["prev_status"] = prev_benches.get(b["id"], {}).get("status")
        if b["status"] == "missing":
            for old in prev_metrics.values():
                if old["bench"] == b["id"] and old["headline"] and (previous or {}).get("schema") == 2:
                    c.metrics.append(dict(old, value=None, n=None, passed=None))
    case_comparison = compare_cases(c.case_outcomes, previous, meta)
    by_bench = {b["id"]: b for b in c.benchmarks}
    for m in c.metrics:
        old = prev_metrics.get(m["id"], {})
        prev = old.get("value")
        if prev is not None and previous.get("schema") == 1 and m["kind"] == "score":
            prev *= m["scale"] / 100
        bench = by_bench[m["bench"]]
        m["capability"] = bench["capability"]
        m["prev"] = prev
        if m["kind"] == "score" and prev is not None and previous.get("schema") == 2:
            m["prev_scale"] = old.get("scale", m["scale"])
        m["prev_n"] = old.get("n")
        if m["id"].endswith(".avg_reward"):
            m["prev_n"] = prev_benches.get(m["bench"], {}).get("valid_simulations")
        m["prev_passed"] = old.get("passed")
        m["delta"] = None
        # Missing rows may have been carried forward from an older scorecard.
        m.pop("comparison_reason", None)
        m.pop("coverage_mismatch", None)
        if m["kind"] != "state" and prev is not None and m["value"] is not None:
            reason = None
            if m["kind"] == "score":
                reason = comparison_reason(m, old, bench, prev_benches.get(m["bench"], {}),
                                           case_comparison["groups"], meta, previous["run"])
            if reason:
                m["comparison_reason"] = reason
                m["coverage_mismatch"] = True
            else:
                m["delta"] = m["value"] - prev
    card = {"schema": 2, "run": meta, "previous_run": (previous or {}).get("run"),
            "threshold": threshold, "sections": SECTIONS, "benchmarks": c.benchmarks, "metrics": c.metrics}
    card["case_outcomes"] = c.case_outcomes
    card["case_comparison"] = case_comparison
    card["dimensions"] = dimension_changes(card)
    card["conclusions"] = conclusions(card)
    return card


def conclusions(card):
    th = card["threshold"]
    benches = card["benchmarks"]
    scores = [m for m in card["metrics"] if m["kind"] == "score"]
    has_prev = card.get("previous_run") is not None

    ok = [b for b in benches if b["status"] == "ok"]
    partial = [b for b in benches if b["status"] == "partial"]
    failed = [b for b in benches if b["status"] == "failed"]
    missing = [b for b in benches if b["status"] == "missing"]

    regressions = sorted([m for m in scores if m["delta"] is not None and m["delta"] <= -th * m["scale"] / 100],
                         key=lambda m: m["delta"] / m["scale"])
    improvements = sorted([m for m in scores if m["delta"] is not None and m["delta"] >= th * m["scale"] / 100],
                          key=lambda m: -m["delta"] / m["scale"])
    head_regress = [m for m in regressions if m["headline"]]

    exclusions = {}
    for m in scores:
        reason = m.get("comparison_reason")
        if reason:
            exclusions[reason] = exclusions.get(reason, 0) + 1
    if missing or failed:
        verdict, level = "评测未全部完成", "bad"
    elif head_regress:
        verdict, level = "主指标有下降，建议复核", "warn"
    elif partial or regressions or any(b.get("scoring_status") == "partial" for b in benches):
        verdict, level = "整体稳定，有局部问题需关注", "warn"
    elif exclusions:
        verdict, level = "部分指标无法对比", "warn"
    elif not has_prev:
        verdict, level = "首次记录", "warn"
    else:
        verdict, level = "整体稳定，无明显退化", "good"

    lines = []
    lines.append("共 %d 个 benchmark：%d 个运行完成，%d 个覆盖不全，%d 个执行失败，%d 个缺失。"
                 % (len(benches), len(ok), len(partial), len(failed), len(missing)))
    partial_scores = [b["label"] for b in benches if result_status(b) == "部分有效"]
    if partial_scores:
        lines.append("已运行用例中有部分未取得有效评分：" + "、".join(partial_scores) + "。")
    for reason, count in sorted(exclusions.items()):
        lines.append("%d 项指标%s，保留原值，不计入升降榜。" % (count, reason))
    unknown_scores = [b["label"] for b in benches if any(c["graded_count"] is None for c in b.get("counts", []))]
    if unknown_scores:
        lines.append("逐题有效评分数未记录：" + "、".join(unknown_scores) + "。")
    if card.get("baseline"):
        lines.append(baseline_text(card["baseline"]))
    elif not has_prev:
        lines.append("没有可用的历史评分卡，本次只展示实测值。")
    return {
        "verdict": verdict,
        "level": level,
        "lines": lines,
        "regressions": [m["id"] for m in regressions[:6]],
        "improvements": [m["id"] for m in improvements[:6]],
        "problems": [b["id"] for b in benches if b["status"] != "ok" or b["issues"]],
    }


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

STATUS_TEXT = {"ok": "运行完成", "partial": "覆盖不全", "failed": "失败", "missing": "缺失"}


def esc(s):
    return html.escape("" if s is None else str(s))


def fmt(v, unit="分", digits=1):
    if v is None:
        return "–"
    if unit == "tokens":
        return "{:,.0f}".format(v)
    if unit == "%":
        return ("%." + str(digits) + "f%%") % v
    if unit == "s":
        return "%.1fs" % v
    return ("%." + str(digits) + "f") % v


def delta_html(delta, higher_is_better=True, threshold=0.0, unit="分", is_new=False):
    if is_new:
        return '<span class="d new">新增</span>'
    if delta is None:
        return '<span class="d flat">–</span>'
    good = delta > 0 if higher_is_better else delta < 0
    if abs(delta) < max(threshold, 1e-9):
        cls, arrow = "flat", "→"
    else:
        cls, arrow = ("up" if good else "down"), ("▲" if delta > 0 else "▼")
    if unit == "tokens":
        text = "{:+,.0f}".format(delta)
    elif unit == "%":
        text = "%+.1f pt" % delta
    elif unit == "s":
        text = "%+.1fs" % delta
    else:
        text = "%+.1f" % delta
    return '<span class="d %s">%s %s</span>' % (cls, arrow, text)


def agent_case_details(card):
    rows = index_case_rows(card.get("case_outcomes", {}).get("anthropic_skills.agent_suite", []))
    groups = {"doc": "文档", "extra": "附加", "composed": "组合", "": "组合"}
    statuses = {True: "通过", False: "未通过", None: "执行异常"}
    bench = bench_lookup(card).get("anthropic_skills", {})
    failures = {(f["name"], f["group"]): f for f in bench.get("case_failures", [])}
    failure_types = {"assertion_failure": "用例未达预期", "execution_error": "执行异常"}
    details = []
    for (name, group), value in rows.items():
        failure = failures.get((name, group), {})
        fallback = "—" if value is True else "未记录"
        details.append((groups.get(group, group), name, statuses[value],
                        failure_types.get(failure.get("failure_type"), fallback), failure.get("reason") or fallback))
    return details


def skillcraft_tables(card, bench):
    counts = bench.get("arm_counts") or {}
    by_arm = bench.get("case_diagnostics") or {}
    summary, cases = [], []
    execution = {"": "正常", "tool_iteration_limit": "达到工具调用上限", "timeout": "执行超时", "agent_error": "Agent 执行异常"}
    for arm, label in SKILLCRAFT_ARMS:
        totals = counts.get(arm, {})
        summary.append([label] + [totals.get(key, "未记录") for key in SKILLCRAFT_COUNTS])
        diagnostics = {(d["task"], d["variant"]): d for d in by_arm.get(arm, [])}
        # The producer only records exceptions. Absence means normal only in an intact list.
        default = {}
        if arm in by_arm and arm not in bench.get("incomplete_case_diagnostics", ()):
            default = {"execution_issue": "", "eval_error": False}
        verdicts = index_case_rows(card["case_outcomes"].get("skillcraft." + arm + "_pass", []))
        for (task, variant), passed in sorted(verdicts.items(), key=lambda row: (row[0] not in diagnostics, row[0])):
            detail = diagnostics.get((task, variant), default)
            verdict = {True: "通过", False: "未通过", None: "未评分"}[passed]
            evaluator = {True: "评分器异常", False: "缺少判定" if passed is None else "正常"}
            cases.append((label, (task + " " + variant).strip(), verdict,
                          execution.get(detail.get("execution_issue"), "未记录"),
                          evaluator.get(detail.get("eval_error"), "未记录")))
    if counts or by_arm or cases:
        yield "验收与执行汇总", ("分组", "验收通过", "已评分", "未评分", "Agent 执行异常", "评分器异常", "无异常且已评分"), summary
    if cases:
        yield "逐题验收与执行明细", ("分组", "用例", "产物验收", "Agent 执行", "评分器"), cases


def metric_value(m, previous=False):
    value = m["prev" if previous else "value"]
    if value is None:
        return "—"
    if m["kind"] == "state":
        if m["id"] == "anthropic_skills.agent_execution":
            return {"completed": "执行完成", "error": "执行异常"}.get(value, value)
        if m["id"] == "anthropic_skills.agent_suite":
            return {"passed": "全过", "failed": "未全过", "error": "未能判定"}.get(value, value)
        return {"passed": "通过", "failed": "失败", "missing": "缺失"}.get(value, value)
    unit = m["unit"]
    if unit == "0–1":
        text = "%.3f" % value
        if m["id"].endswith(".avg_reward"):
            n = m.get("prev_n" if previous else "n")
            return text + ("（分母 %d 次）" % n if n is not None else "（分母未记录）")
        return text
    if unit == "百分点":
        return "%+.1f 个百分点" % value
    text = fmt(value, unit)
    passed, total = (m.get("prev_passed"), m.get("prev_n")) if previous else (m.get("passed"), m.get("n"))
    if passed is not None and total is not None:
        return "%s/%s · %s" % (passed, total, text)
    return text


def metric_change(m):
    reason = m.get("comparison_reason")
    if reason and reason != "覆盖不同":
        return reason
    if m["value"] is None or m["prev"] is None:
        return "—"
    if m["kind"] == "state":
        return "持平" if m["value"] == m["prev"] else "%s → %s" % (metric_value(m, True), metric_value(m))
    change = m["value"] - m["prev"]
    if m["unit"] in ("%", "百分点"):
        return signed_points(change, 2) + " 个百分点"
    if m["unit"] == "分":
        return signed_points(change, 2) + " 分"
    return signed_points(change, 3 if m["unit"] == "0–1" else 2)


CSS = """
*{box-sizing:border-box}
html{scroll-padding-top:16px}
body{margin:0;background:#f4f6f9;color:#1f2329;font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei","Noto Sans CJK SC",sans-serif}
.wrap{max-width:1180px;margin:0 auto;padding:24px}
h1{font-size:22px;margin:0 0 4px}
h2{font-size:17px;margin:0 0 12px}
h3{font-size:14px;margin:4px 0 6px;color:#4e5969}
h4{margin:15px 0 6px}
a{color:#2455a4}
a[data-bench]{text-decoration:none}
a[data-bench]:hover{text-decoration:underline}
a:focus-visible,button:focus-visible,summary:focus-visible{outline:2px solid #3b6cf6;outline-offset:3px}
.meta{color:#6b7280;font-size:12.5px;display:flex;align-items:baseline;flex-wrap:wrap;row-gap:3px}
.meta b{color:#1f2329;font-weight:600}
.meta span:not(:last-child)::after{content:"·";margin:0 8px;color:#a0a7b2}
.note{color:#687484;font-size:12px}
.sample-note{margin:2px 0 5px;color:#667085}
.card{background:#fff;border-radius:10px;padding:18px 20px;margin:16px 0;box-shadow:0 1px 2px rgba(16,24,40,.06)}
.legend{font-size:12px;color:#6b7280;margin-bottom:6px}
.overview-head{display:flex;align-items:baseline;justify-content:space-between;gap:10px;flex-wrap:wrap}
.overview-head h2{margin-bottom:4px}
.overview-head span{font-size:12px;color:#586576}
.caps{display:grid;grid-auto-flow:column;grid-auto-columns:minmax(126px,1fr);gap:8px;overflow-x:auto;padding:2px 1px 6px;margin:8px 0 14px}
.cap{display:flex;flex-direction:column;justify-content:space-between;gap:8px;min-width:0;border:1px solid #e5e8ef;border-radius:8px;padding:10px;color:#19395c;text-decoration:none}
.cap:hover,.cap:focus-visible{border-color:#3b6cf6;background:#f6f9ff}
.cap strong{font-size:13px;line-height:1.45}
.cap small{color:#647184;font-size:12px}
.cap-value{display:block;font-weight:700;font-size:20px;line-height:1.3;font-variant-numeric:tabular-nums}
.section,summary{font-weight:650;font-size:16px;color:#19395c}
.section{margin:18px 0 8px;border-left:3px solid #3b6cf6;padding-left:10px}
.scroll{overflow-x:auto}
.scroll table{min-width:690px}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:7px 8px;border-bottom:1px solid #eef0f4;text-align:left;vertical-align:top}
th{color:#6b7280;font-weight:500;background:#fafbfc}
td,.num{font-variant-numeric:tabular-nums}
td.num{text-align:right}
.pair-title{margin:24px 0 8px;scroll-margin-top:14px}
.pair-title h3{margin:0 0 4px}
.pair-title p{margin:0;color:#52627b;font-size:13px}
.pair-table{width:100%;table-layout:fixed;font-variant-numeric:tabular-nums}
.pair-table th,.pair-table td{vertical-align:middle;line-height:1.35;text-align:left}
.pair-table thead th{font-size:12px}
.pair-table small,.pair-label,.pair-val{display:block}
.pair-table small{font-weight:400}
.failed-cases{margin:14px 0 18px}.failed-cases h4{display:flex;align-items:baseline;gap:9px;margin:0 0 8px}.failed-cases h4 span,.fc-head span{color:#556780;font-size:12px;font-weight:400}.failed-cases ul{list-style:none;margin:0;padding:0}.fc{margin:7px 0 12px;padding:13px 16px;border:1px solid #dfe7f3;border-radius:9px;background:#f8faff;color:#203652;overflow-wrap:anywhere}.fc-head{display:flex;align-items:center;flex-wrap:wrap;gap:10px}.fc-head small{padding:1px 7px;background:#fff0ea;color:#a7321f;border-radius:4px;font-size:11px}.fc dl{display:grid;grid-template-columns:76px 1fr;gap:5px;margin:10px 0 6px}.fc dt{color:#536783;font-size:13px}.fc dd{margin:0;font-size:14px}.fc-proof{font-size:12px;color:#485d78;border-top:1px solid #dfe7f3;padding-top:7px;margin-top:8px}.failed-cases details>summary{color:#2453a0;cursor:pointer}
.report-conclusion{border-left:3px solid #416cf5}.report-conclusion h2{margin-bottom:8px}.report-conclusion p{margin:4px 0;line-height:1.75}.report-conclusion .finding{white-space:nowrap}.report-conclusion .gain{color:#087a44}.report-conclusion .loss{color:#bc3531}
.native-scores .pair-val{white-space:nowrap}
.pair-title{border-top:1px solid #dce3ee;padding-top:24px;margin-top:24px}
.pair-title h3{font-size:20px;color:#192d47}
.score-section{margin:20px 0 9px;font-weight:650;font-size:15px;color:#263f60}
.score-sheet{border:1px solid #dbe3ed;border-radius:9px;overflow:hidden}
.score-sheet .pair-table{min-width:0;border-collapse:separate;border-spacing:0}
.score-sheet .pair-table thead th{padding:9px 12px;background:#f4f7fb;color:#51637a;border-bottom:1px solid #dce4ef}
.score-sheet .pair-table thead th:nth-child(1){width:20%}
.score-sheet .pair-table thead th:nth-child(2){width:50%}
.score-sheet .pair-table thead th:nth-child(3),.score-sheet .pair-table thead th:nth-child(4){width:15%;text-align:right}
.score-sheet .pair-table tbody th,.score-sheet .pair-table tbody td{padding:12px;background:transparent;border-bottom:1px solid #e8edf3}
.score-sheet .pair-table tbody tr:last-child>*{border-bottom:0}
.score-sheet .pair-table tbody tr:hover{background:#f8faff}
.score-sheet .pair-table th a{font-weight:650;font-size:14px;color:#245396}
.score-sheet .pair-table th small{font-size:11px;line-height:1.5;margin-top:3px;color:#617086}
.native-scores{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));column-gap:10px;row-gap:10px}
.native-scores .pair-label{font-size:11.5px;color:#526479;margin:0;line-height:1.4}
.native-scores .pair-val{font-weight:650;font-size:16px;line-height:1.4;color:#152e4c}
.score-sheet .pair-table td.volume{text-align:right;font-size:12.5px;color:#394b63}
.volume-line{display:block;line-height:1.65}
.mobile-caption{display:none}
@media(max-width:1050px) and (min-width:761px){.native-scores{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:760px){
  .score-sheet{border-radius:8px}
  .score-sheet .pair-table,.score-sheet .pair-table tbody{display:block;width:100%}
  .score-sheet .pair-table thead{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
  .score-sheet .pair-table tbody tr{display:grid;grid-template-columns:1fr 1fr;padding:12px 14px;column-gap:12px;row-gap:9px;border-bottom:1px solid #dce4ef}
  .score-sheet .pair-table tbody tr:last-child{border:0}
  .score-sheet .pair-table tbody th,.score-sheet .pair-table tbody td{padding:0;border:0}
  .score-sheet .pair-table tbody th,.score-sheet .score-values{grid-column:1/-1}
  .score-sheet .pair-table th small{display:inline;margin-left:8px}
  .native-scores{grid-template-columns:repeat(2,minmax(0,1fr));gap:6px}
  .score-sheet .pair-table td.volume{text-align:left;border-top:1px solid #eef1f6;padding-top:6px}
  .mobile-caption{display:block;color:#5e7086;font-size:11px}
}
small{color:#586576}
.st{padding:1px 7px;border-radius:4px;font-size:12px}
.st.ok{background:#e7f6ee;color:#0e7a47}
.st.partial{background:#fff4e0;color:#b25e00}
.st.failed,.st.missing{background:#fdecea;color:#b3261e}
.d{font-weight:600;white-space:nowrap}
.up{color:#14834e}.down{color:#bb382d}.flat{color:#697482}
.d.up{color:#14965a}.d.down{color:#d23f31}.d.flat{color:#8a919f}.d.new{color:#3b6cf6}
details{border-top:1px solid #e4eaf1;padding:14px 0}
summary{cursor:pointer}
.calculation{padding:9px 0 0;margin-top:12px}
.calculation summary{font-size:13px}
.calculation p{margin:5px 0}
.card article{padding:6px 0;overflow-wrap:anywhere}
.card article h3,dialog article h3{font-size:15px;color:#1f2329}
article details{padding:6px 0}
.detail-block>summary{font-size:15px}
.detail-block .scroll .detail-table{min-width:560px;table-layout:fixed}
.detail-table th:first-child{width:35%}
.detail-table small{color:#647184}
.native-bar{display:block;height:5px;background:#f1f3f7;position:relative;margin-top:4px}
.native-bar i{position:absolute;display:block;height:5px;background:#3b6cf6;border-radius:1px}
.native-bar .prior{background:#aab8cd}
.native-bar.signed:before{content:"";border-left:1px solid #8191aa;height:7px;position:absolute;left:50%;top:-1px}
.mini{margin:0;padding-left:18px}
.mini li{margin:2px 0;font-variant-numeric:tabular-nums}
dialog{width:min(800px,94vw);max-height:86vh;padding:18px 22px;border:1px solid #dbe2ee;border-radius:10px;color:#1f2329;box-shadow:0 12px 54px #0f172a38}
dialog:not([open]){display:none}
dialog::backdrop{background:#202b414d}
dialog button{float:right;position:sticky;top:0;background:white;border:1px solid #d9dfeb;border-radius:6px;padding:4px 10px;font:inherit;cursor:pointer;color:#445166}
dialog h3{margin:2px 56px 8px 0}
dialog .scroll table{min-width:520px}
dialog article{overflow-wrap:anywhere}
footer{color:#8a919f;font-size:12px;margin:24px 0}
@media(max-width:650px){
  .wrap{padding:12px}
  .card{padding:14px 12px;margin:12px 0}
  .cap{padding:8px}
  .meta{line-height:1.8}
  dialog{padding:13px}
  .detail-block{padding:10px 0}
}
@media print{.delta-fill,.native-bar i{print-color-adjust:exact;-webkit-print-color-adjust:exact}}
.delta-legend{display:flex;align-items:center;gap:7px;flex-wrap:wrap;margin:0 0 8px;font-size:12px;color:#586576}
.delta-key{display:inline-block;width:10px;height:10px;background:#3b6cf6;border-radius:2px}
.delta-scroll{overflow-x:auto;scrollbar-width:thin}
.delta-plot{--axis:38px;--height:172px;display:grid;grid-template-columns:var(--axis) minmax(0,1fr);row-gap:3px;font-variant-numeric:tabular-nums}
.delta-groups{grid-column:2;display:grid;align-items:end;gap:0}
.delta-group{display:block;padding:0 0 3px;border-bottom:2px solid #dfe7fa;margin:0 3px;text-align:center;font-size:12px;font-weight:600;color:#53637d}
.delta-y{position:relative;height:var(--height);font-size:11px;color:#758194;text-align:right}
.delta-y span{position:absolute;right:7px;transform:translateY(-50%)}
.delta-bars{position:relative;display:grid}
.delta-rule{height:1px;pointer-events:none;position:absolute;left:0;right:0;background:#edf0f5}
.delta-rule.delta-zero{height:1px;background:#9eacbe}
.delta-column{position:relative;display:block;min-width:0;text-align:center;text-decoration:none!important;color:#374151!important;border-radius:3px;outline-offset:-2px}
.delta-column:hover,.delta-column:focus-visible{background:#3b6cf608;outline:1px solid #aec5ff}
.delta-stage{display:block;height:var(--height);position:relative}
.bar-slot{position:absolute;inset:0}
.bar-slot.prior{right:50%}.bar-slot.current{left:50%}
.bar-slot.prior .delta-fill,.delta-key.prior{background:#aab8cd}
.bar-slot.prior .delta-reading{color:#526178}
.bar-slot.prior .delta-fill,.bar-slot.current .delta-fill{width:78%;left:11%}
.delta-fill{position:absolute;left:28%;width:44%;background:#3b6cf6;border-radius:3px 3px 0 0}
.delta-fill.delta-negative{border-radius:0 0 3px 3px}
.delta-reading{position:absolute;left:0;width:100%;white-space:nowrap;text-align:center;font-size:12px;line-height:16px;font-weight:650}
.delta-reading.delta-up{transform:translateY(-100%);color:#0e7a47}
.delta-reading.delta-down{color:#b3261e}
.delta-reading.delta-flat{transform:translateY(-100%);color:#586576}
.delta-na{display:inline-block;background:#f7f8fa;border:1px dashed #c8d0dd;border-radius:4px;color:#596779;padding:1px 4px;font-size:10.5px;line-height:1.4;max-width:95%;width:max-content}
.delta-label{display:block;font-size:11.5px;font-weight:550;line-height:1.35;margin:0 2px;padding:1px 0 4px;color:#354255;overflow-wrap:anywhere}
.delta-reading.delta-raw{color:#374151}
.delta-reading.delta-raw-above{transform:translateY(-100%)}
"""

# All chart marks, measurements and case details are rendered into the HTML.
# Browsers that permit scripts add a dialog to the existing in-page links.
DETAIL_DIALOG = """
<dialog id="bench-dialog" aria-label="Benchmark 指标与用例"><button type="button" autofocus>关闭</button><div></div></dialog>
<script>
(function(){
  var dialog=document.getElementById('bench-dialog');
  if(typeof dialog.showModal!=='function')return;
  var content=dialog.querySelector('div');
  dialog.querySelector('button').onclick=function(){dialog.close()};
  dialog.addEventListener('close',function(){content.textContent=''});
  document.addEventListener('click',function(event){
    var link=event.target.closest('a[data-bench]');
    if(!link||event.ctrlKey||event.metaKey||event.shiftKey||event.altKey)return;
    var target=document.getElementById(link.hash.slice(1));
    if(!target)return;
    event.preventDefault();
    var copy=target.cloneNode(true);
    copy.removeAttribute('id');
    copy.querySelectorAll('[id]').forEach(function(node){node.removeAttribute('id')});
    content.appendChild(copy);
    dialog.showModal();
  });
}());
</script>
"""


def metric_lookup(card):
    return {m["id"]: m for m in card["metrics"]}


def bench_lookup(card):
    return {b["id"]: b for b in card["benchmarks"]}


def signed_points(value, digits=1):
    if value is None:
        return "—"
    shown = round(value, digits)
    return "%+.*f" % (digits, shown) if shown else "%.*f" % (digits, 0)


def change_color(reading):
    if reading.startswith("+"):
        return "up"
    if reading.startswith("-"):
        return "down"
    return "flat"


def bench_link(bid, text):
    return '<a href="#bench-%s" data-bench>%s</a>' % (esc(bid), esc(text))


def count_text(bench, graded):
    parts = []
    for counts in bench.get("counts", []):
        n = counts["graded_count" if graded else "run_count"]
        total = counts["run_count" if graded else "expected_count"]
        if n is None:
            text = "未记录"
        else:
            text = ("%d/%d" % (n, total) if total is not None else str(n)) + " " + counts["unit"]
        parts.append((counts["group"] + " " if counts["group"] else "") + text)
    return " · ".join(parts) or "—"


def result_status(bench):
    if bench.get("scoring_status") == "partial" and bench["status"] in ("ok", "partial"):
        return "部分有效"
    return STATUS_TEXT[bench["status"]]


def status_badge(bench):
    label = result_status(bench)
    style = "partial" if label == "部分有效" else bench["status"]
    return '<span class="st %s">%s</span>' % (esc(style), esc(label))



def primary_score(bench, metrics, field):
    primary = [metrics.get(mid, {}) for mid in bench["metrics"]]
    if not primary:
        return None
    points = []
    for metric in primary:
        value = metric.get(field)
        scale = metric.get("prev_scale", metric.get("scale")) if field == "prev" else metric.get("scale")
        if not isinstance(value, (int, float)) or not isinstance(scale, (int, float)) or scale <= 0:
            return None
        points.append(100 * value / scale)
    return sum(points) / len(points)


def dimension_score(rows, metrics, field):
    scores = [primary_score(row, metrics, field) for row in rows]
    if not scores or None in scores:
        return None
    return sum(scores) / len(scores)


def overview_plot(card):
    compare = card.get("previous_run") is not None
    metrics = metric_lookup(card)
    groups = {}
    for dimension in card["dimensions"]:
        rows = groups.setdefault(dimension["section"], [])
        for bench in dimension["benchmarks"]:
            bid, label = bench["id"], bench["label"]
            if compare:
                bars = []
                for field, series in (("prev", "prior"), ("value", "current")):
                    score = primary_score(bench, metrics, field)
                    bars.append((series, score, "—" if score is None else "%.1f" % score))
                rows.append((bid, label, bars, bench["reason"]))
            else:
                present = [metrics[mid] for mid in bench["metrics"]
                           if mid in metrics and metrics[mid].get("value") is not None]
                if not present:
                    rows.append((bid, label, [], "无当次主指标"))
                for m in present:
                    value, unit = m["value"], m["unit"]
                    if unit == "0–1":
                        reading = "%.3f / 1" % value
                    elif unit == "百分点":
                        reading = "%+.1f 个百分点" % value
                    else:
                        reading = fmt(value, unit)
                    rows.append((bid, label + " · " + m["label"], [("single", 100 * value / m["scale"], reading)], None))
    rows = [row for group in groups.values() for row in group]
    if not rows:
        return ""
    values = [value for _, _, bars, _ in rows for _, value, _ in bars if value is not None]
    step = max(25, math.ceil(max((abs(v) for v in values), default=0) / 4))
    lowest_tick = min(0, math.floor(min(values, default=0) / step))
    ticks = [i * step for i in range(lowest_tick, 5)]
    if compare:
        legend = ('<span class="delta-key prior"></span>基线 <span class="delta-key"></span>本次'
                  '　主指标按各自量程折算为标准化点，多项主指标等权平均。')
    else:
        legend = '<span class="delta-key"></span>首次记录，本次主指标标注实测值。纵轴为各指标量程的百分比。'

    def ordinate(value):
        # Keep a margin above and below the data for the native-value labels.
        return 90 - 80 * (value - ticks[0]) / (ticks[-1] - ticks[0])

    grid = "grid-template-columns:repeat(%d,minmax(0,1fr))" % len(rows)
    width = 38 + (88 if compare else 94) * len(rows)
    parts = ['<div class="delta-legend">%s</div>' % legend,
             '<div class="delta-scroll"><div class="delta-plot" style="min-width:%dpx">' % width,
             '<div class="delta-groups" style="%s">' % grid]
    for name, group in groups.items():
        if group:
            parts.append('<span class="delta-group" style="grid-column:span %d">%s</span>' % (len(group), esc(name)))
    parts.append('</div><div class="delta-y" aria-hidden="true">')
    guides = []
    for value in ticks:
        top = ordinate(value)
        label = "%g" % value if compare else "%g%%" % value
        parts.append('<span style="top:%.3f%%">%s</span>' % (top, label))
        guides.append('<i aria-hidden="true" class="delta-rule%s" style="top:calc(var(--height) * %.6f)"></i>' %
                      (" delta-zero" if value == 0 else "", top / 100))
    parts.extend(['</div><div class="delta-bars" style="%s">' % grid, "".join(guides)])
    zero = ordinate(0)
    # Provide sensible break points for benchmark names at narrow column widths.
    breaks = {"ActivationBench": "Activation<wbr>Bench", "Anthropic Skills": "Anthropic<wbr> Skills",
              "LongMemEval": "LongMem<wbr>Eval", "MT-Bench-101 摘要": "MT-Bench-101<wbr> 摘要"}
    for bid, label, bars, reason in rows:
        readings = [({"prior": "基线 ", "current": "本次 ", "single": ""}[series] + reading)
                    for series, _, reading in bars]
        tooltip = " · ".join([label] + readings + ([reason] if reason else []))
        parts.append('<a class="delta-column" href="#bench-%s" data-bench title="%s" aria-label="%s">'
                     '<span class="delta-stage">' % (esc(bid), esc(tooltip), esc(tooltip)))
        for series, value, reading in bars:
            if value is None:
                continue
            y = ordinate(value)
            parts.append('<span class="bar-slot %s"><span class="delta-fill%s" style="top:%.3f%%;height:%.3f%%"></span>'
                         '<b class="delta-reading delta-raw%s" style="top:%.3f%%">%s</b></span>' %
                         (series, " delta-negative" if value < 0 else "", min(zero, y), abs(y - zero),
                          " delta-raw-above" if value >= 0 else "", y, esc(reading)))
        parts.append('</span><span class="delta-label">%s</span>' % breaks.get(label, esc(label)))
        if reason:
            parts.append('<span class="delta-na">%s</span>' % esc(reason))
        parts.append('</a>')
    parts.append('</div></div></div>')
    return "".join(parts)


def case_details(key, group):
    mode = esc(CASE_SERIES[key][1])
    if group["status"] != "compared":
        reasons = {"no_previous_cases": "基线缺少用例明细", "no_current_cases": "本次缺少用例明细",
                   "revision": "数据版本不同或缺少版本"}
        return '<p id="cases-%s">%s · %s</p>' % (esc(key), mode, reasons[group["status"]])
    p = ['<div id="cases-%s"><b>%s</b> · 可比 %d 条，未纳入 %d 条' %
         (esc(key), mode, group["matched"], group["excluded"])]
    passed, failed = group["new_pass"], group["new_fail"]
    if group["matched"]:
        delta = 100.0 * (len(passed) - len(failed)) / group["matched"]
        reading = signed_points(delta)
        p.append(' · 共同样本通过率变化 <span class="%s">%s 个百分点</span>' % (change_color(reading), reading))
    for title, pairs in (("新增通过（失败 → 通过）", passed), ("新增失败（通过 → 失败）", failed)):
        if pairs:
            items = "".join("<li><code>%s</code> %s</li>" % (esc(cid), esc(variant)) for cid, variant in pairs)
            p.append('<details><summary>%s · %d 条</summary><ul>%s</ul></details>' % (title, len(pairs), items))
    if not passed and not failed:
        p.append(' · 新增通过 0，新增失败 0')
    p.append('</div>')
    return "".join(p)


def case_change_section(card):
    comparison = card["case_comparison"]
    if comparison["status"] == "no_baseline":
        return ""
    p = ['<section class="card" id="case-changes"><h2>用例通过与失败变化</h2>']
    if comparison["status"] == "legacy":
        p.append('<p class="note">基线缺少逐用例判定。</p>')
    else:
        p.append('<p class="note">按同一用例、模式和轮次配对。点击名称查看用例 ID 和配对数量。</p>')
        changed = []
        for key, g in comparison["groups"].items():
            if g.get("new_pass") or g.get("new_fail"):
                changed.append('<li><a href="#cases-%s">%s · %s</a>　新增通过 %d，新增失败 %d</li>' %
                               (esc(key), esc(CASE_SERIES[key][0]), esc(CASE_SERIES[key][1]),
                                len(g["new_pass"]), len(g["new_fail"])))
        if changed:
            p.append('<ul class="mini">%s</ul>' % "".join(changed))
        elif any(g.get("matched") for g in comparison["groups"].values()):
            p.append('<p>已配对的用例没有通过状态变化。</p>')
        else:
            p.append('<p>缺少可配对的用例判定。</p>')
        p.append('<p class="note">τ² 按单次 reward ≥ 1 判断通过，部分奖励变化也会影响平均奖励。'
                 'RAGAS、F1 等连续指标的变化须结合原始得分解读。</p>')
    return "".join(p) + '</section>'


def detail_value(m, previous):
    text = esc(metric_value(m, previous))
    value = m["prev" if previous else "value"]
    if value is None or m["kind"] != "score":
        return text
    signed = m["unit"] == "百分点" or min(m.get("value") or 0, m.get("prev") or 0) < 0
    width = min(1, abs(value) / m["scale"]) * (50 if signed else 100)
    left = (50 - width if value < 0 else 50) if signed else 0
    return ('%s<span class="native-bar %s" aria-hidden="true"><i class="%s" style="left:%.4f%%;width:%.4f%%"></i></span>' %
            (text, "signed" if signed else "", "prior" if previous else "current", left, width))


def benchmark_detail(card, row, bench, metrics):
    p = ['<article id="bench-%s"><h3>%s　%s</h3>' % (esc(bench["id"]), esc(bench["label"]), status_badge(bench))]
    p.append(failed_case_section(card, bench))
    notes = ["已运行 " + count_text(bench, False), "有效评分 " + count_text(bench, True), bench.get("coverage"), bench.get("note")] + bench["issues"]
    if row["reason"] and card.get("previous_run") is not None:
        notes.append("未纳入维度比较：" + row["reason"])
    p.extend('<p class="note">%s</p>' % esc(item) for item in notes if item)
    ms = [m for m in metrics if m["kind"] != "efficiency"]
    if ms:
        p.append('<p class="note">灰柱为基线，蓝柱为本次。每行使用该指标自身的量程。</p>'
                 '<div class="scroll"><table class="detail-table"><thead><tr><th>指标 / 单位</th><th>基线</th><th>本次</th><th>实测变化</th></tr></thead><tbody>')
        for m in ms:
            label = '%s <small>%s%s</small>' % (esc(m["label"]), esc(m["unit"]),
                                                ' · 主指标' if m["id"] in row["metrics"] else '')
            change = metric_change(m)
            p.append('<tr><td>%s</td><td>%s</td><td>%s</td><td class="%s">%s</td></tr>' %
                     (label, detail_value(m, True), detail_value(m, False), change_color(change), esc(change)))
        p.append('</tbody></table></div>')
    if bench["id"] == "anthropic_skills":
        agent = agent_case_details(card)
        if agent:
            p.append('<h4>Agent 用例结果</h4><div class="scroll"><table><thead><tr><th>分组</th><th>用例</th><th>本次结果</th><th>失败类型</th><th>原因</th></tr></thead><tbody>')
            for fields in agent:
                p.append("<tr>" + "".join("<td>%s</td>" % esc(item) for item in fields) + "</tr>")
            p.append('</tbody></table></div>')
    if bench["id"] == "skillcraft":
        for title, headings, rows in skillcraft_tables(card, bench):
            folded = title == "逐题验收与执行明细"
            p.append("<details><summary>%s</summary>" % title if folded else "<h4>%s</h4>" % title)
            p.append('<div class="scroll"><table><thead><tr>' + "".join("<th>%s</th>" % h for h in headings)
                     + '</tr></thead><tbody>')
            for fields in rows:
                p.append("<tr>" + "".join("<td>%s</td>" % esc(v) for v in fields) + "</tr>")
            p.append("</tbody></table></div>")
            if folded:
                p.append("</details>")
    groups = [(key, group) for key, group in card["case_comparison"]["groups"].items()
              if key.split(".")[0] == bench["id"]]
    if groups:
        p.append('<h4>用例变化</h4>')
        p.extend(case_details(key, group) for key, group in groups)
    return "".join(p) + '</article>'


# Display selection is independent of the primary metrics used by the overview chart.
SCORE_COLUMNS = {
    "toolsearch": [("mode_" + mode, mode + " 通过率") for mode in ("none", "keyword", "embedding", "dispatch")],
    "activationbench": [("static", "静态挂载通过率"), ("dynamic", "动态激活通过率")],
    "anthropic_skills": [("tool_suite", "工具套件"), ("agent_pass_rate", "Agent 用例通过率")],
    "rag": [("answer_correctness", "答案正确性"), ("faithfulness", "忠实度"), ("context_recall", "上下文召回率")],
    "memory-locomo": [("f1", "总体 F1")],
    "summary-mtbench": [("overall", "综合分"), ("consistency", "一致性"), ("retention", "信息保留率")],
    "summary-lme": [("llm_score_summary", "摘要模式 · 语义评分"), ("f1_summary", "摘要模式 · F1")],
    "summary-qmsum": [("rouge_" + key + "_summary", "摘要模式 · ROUGE-" + key.upper()) for key in ("1", "2", "l")],
    "skillcraft": [("baseline_pass", "基线组通过率"), ("evolution_pass", "进化组通过率")],
    "agent_task": [("avg_reward", "平均奖励（有效模拟）"), ("pass_hat_1", "pass^1（全部模拟）")],
    "gaia": [("accuracy", "准确率")],
}


def score_table(card, benches, metrics, section):
    parts = ['<h3 class="section score-section">%s</h3><div class="scroll score-sheet"><table class="pair-table">' % esc(section),
             '<thead><tr><th scope="col">Benchmark</th><th scope="col">评测成绩</th><th scope="col">已运行</th>'
             '<th scope="col">有效评分¹</th></tr></thead><tbody>']
    for dim in card["dimensions"]:
        if dim["section"] != section:
            continue
        for index, row in enumerate(dim["benchmarks"]):
            bid = row["id"]
            bench = benches[bid]
            anchor = ' id="cap-%s"' % esc(dim["id"]) if index == 0 else ''
            parts.append('<tr%s><th scope="row">%s<small>%s</small></th>' %
                         (anchor, bench_link(bid, bench["label"]), esc(dim["label"])))
            parts.append('<td class="score-values"><div class="native-scores">')
            columns = SCORE_COLUMNS.get(bid) or SCORE_COLUMNS.get(dim["id"])
            if columns is None:
                columns = [(k.split(".", 1)[1], metrics[k]["label"]) for k in row["metrics"] if k in metrics]
            for key, label in columns:
                m = metrics.get(bid + "." + key)
                value = "—"
                if m and m["value"] is not None:
                    if m["unit"] == "%":
                        value = ("%.2f" % m["value"]).rstrip("0").rstrip(".") + "%"
                    elif m["unit"] == "0–1":
                        value = "%.3f" % m["value"]
                    else:
                        value = metric_value(m)
                parts.append('<div><span class="pair-label">%s</span><span class="pair-val">%s</span></div>' %
                             (esc(label), esc(value)))
            parts.append('</div></td>')
            for graded, label in ((False, "已运行"), (True, "有效评分¹")):
                parts.append('<td class="volume"><span class="mobile-caption">%s</span>' % label)
                for c in bench.get("counts") or []:
                    parts.append('<span class="volume-line">%s</span>' % esc(count_text({"counts": [c]}, graded)))
                if not bench.get("counts"):
                    parts.append(esc(result_status(bench)))
                parts.append('</td>')
            parts.append('</tr>')
    return "".join(parts) + '</tbody></table></div>'


def conclusion_section(card):
    def run_name(run):
        ref = run.get("framework_version") or run.get("framework_ref") or ""
        number = run.get("build_num")
        return esc(ref) + ("（#%s）" % esc(number) if number else "")

    def change(row):
        return '%s <strong class="%s">%+.1f 点</strong>' % (
            esc(row["label"]), "gain" if row["delta"] > 0 else "loss", row["delta"])

    dims = card["dimensions"]
    benches = card["benchmarks"]
    scored = {m["bench"] for m in card["metrics"] if m["kind"] == "score" and m["value"] is not None}
    for series, rows in card["case_outcomes"].items():
        if any(verdict is not None for verdict in index_case_rows(rows).values()):
            scored.add(series.split(".")[0])
    unscored = [esc(b["label"]) for b in benches if b["id"] not in scored]
    if not unscored:
        scope = "在 %d 个能力维度的 %d 项评测中均有结果" % (len(dims), len(benches))
    else:
        scope = "有 %d/%d 项评测取得成绩，未取得成绩的评测为 %s" % (
            len(benches) - len(unscored), len(benches), "、".join(unscored))
    parts = ['<section class="card report-conclusion"><h2>报告结论</h2><p>本次 %s %s。</p>' %
             (run_name(card["run"]), scope)]
    prior = card.get("previous_run")
    if prior is None:
        return "".join(parts) + '<p>本次没有可用于对比的基线。</p></section>'
    changes = [b for d in dims for b in d["benchmarks"] if b["delta"] is not None]
    threshold = card["threshold"]
    up = sorted((r for r in changes if r["delta"] > 0 and r["delta"] >= threshold), key=lambda r: -r["delta"])
    down = sorted((r for r in changes if r["delta"] < 0 and -r["delta"] >= threshold), key=lambda r: r["delta"])
    notes = []
    if up:
        notes.append("工具搜索提升最多（%s）" % change(up[0]) if up[0]["id"] == "toolsearch" else
                     "提升最多的是 " + change(up[0]))
    if down:
        notes.append("回落主要集中在 " + " 和 ".join(change(r) for r in down[:2]))
    if not changes:
        notes.append("缺少可配对的主指标")
    elif not notes and threshold > 0:
        notes.append("可比评测的主指标变化均小于 %g 点" % threshold)
    elif not notes:
        notes.append("可比评测的主指标均持平")
    elif len(up) <= 1 and len(down) <= 2 and len(up) + len(down) < len(changes) and threshold > 0:
        notes.append("其余可比评测的主指标变化均小于 %g 点" % threshold)
    sentence = "，".join(notes)
    if up and down:
        sentence = notes[0] + "。" + "，".join(notes[1:])
    parts.append('<p>与 %s 相比：%s。</p></section>' % (run_name(prior), sentence))
    return "".join(parts)


def failed_case_section(card, bench):
    bid = bench["id"]
    evidence = bench.get("failure_details") or {}
    agent = {(r["name"], r["group"]): r for r in bench.get("case_failures", [])}
    groups = card["case_comparison"]["groups"]
    rows = []
    for key, outcomes in card.get("case_outcomes", {}).items():
        if key.split(".")[0] != bid or key not in CASE_SERIES:
            continue
        new = {tuple(v) for v in groups.get(key, {}).get("new_fail", [])}
        details = {(r["id"], r["variant"]): r for r in evidence.get(key, [])}
        for pair, verdict in index_case_rows(outcomes).items():
            if verdict is not False:
                continue
            cid, variant = pair
            a = agent.get(pair, {})
            if a.get("failure_type") == "execution_error":
                continue
            record = details.get(pair, {})
            goal = record.get("goal") or (("执行 " + cid + " 技能用例。") if bid == "anthropic_skills" else None)
            reason = record.get("reason") or a.get("reason")
            if bid == "anthropic_skills" and not reason:
                reason = "未记录"
            description = "".join("<dt>%s</dt><dd>%s</dd>" % (label, esc(value))
                                  for label, value in (("考察什么", goal), ("为什么没过", reason)) if value)
            if not reason:
                description += "<dt>验收记录</dt><dd>制品只记录了未通过。</dd>"
            rows.append((pair not in new, '<li class="fc"><div class="fc-head"><strong>%s</strong><span>%s</span>%s'
                         '</div><dl>%s</dl></li>' % (esc(cid), esc((CASE_SERIES[key][1] + " " + variant).strip()),
                         '<small>新增失败</small>' if pair in new else '', description)))
    if not rows:
        return ""
    items = [item for _, item in sorted(rows, key=lambda x: x[0])]
    rest = ('<details><summary>查看其余 %d 条</summary><ul>%s</ul></details>' %
            (len(items) - 3, "".join(items[3:]))) if len(items) > 3 else ""
    return ('<section class="failed-cases"><h4>未通过用例 <span>%d 条</span></h4><ul>%s</ul>%s</section>' %
            (len(items), "".join(items[:3]), rest))


def overview_section(card, benches, metrics):
    dimensions = card["dimensions"]
    has_baseline = card.get("previous_run") is not None
    p = ['<section class="card" id="overview"><div class="overview-head"><h2>能力总览</h2></div>',
         overview_plot(card), '<nav class="caps" aria-label="各能力维度">']
    for dim in dimensions:
        rows = dim["benchmarks"]
        current = dimension_score(rows, metrics, "value")
        value = '<span class="cap-value"><small>本次</small> %s</span>' % (
            "—" if current is None else "%.2f" % current)
        if has_baseline:
            previous = dimension_score(rows, metrics, "prev")
            value += '<small>基线 %s</small>' % ("—" if previous is None else "%.2f" % previous)
            incompatible = any(metrics.get(mid, {}).get("comparison_reason") in ("数据版本不同或未知", "指标口径不同")
                               for row in rows for mid in row["metrics"])
            if incompatible:
                value += "<small>数据版本或评分口径不一致，本次不计算分差</small>"
            elif current is not None and previous is not None:
                reading = signed_points(current - previous, 2)
                value += '<small>实测分差 <b class="%s">%s</b></small>' % (change_color(reading), reading)
        else:
            complete = sum(benches[row["id"]]["status"] == "ok" for row in rows)
            value += "<small>%d/%d 项运行完成</small>" % (complete, len(rows))
        p.append('<a class="cap" href="#cap-%s"><strong>%s</strong>%s</a>' %
                 (esc(dim["id"]), esc(dim["label"]), value))
    p.append('</nav>')
    p.append('<div class="pair-title" id="metrics"><h3>各项评测成绩</h3><p>¹ 有效评分按该评测原有的评分记录统计。'
             '用例答错仍计入有效评分。点击 benchmark 名称可查看各项指标及历史分差。</p></div>')
    p.extend(score_table(card, benches, metrics, section) for section, _ in SECTIONS)
    p.append('<details class="calculation"><summary>计算口径与覆盖规则</summary>'
             '<p>已运行列的分母是计划用例数，有效评分列的分母是已运行数。已判定的错误答案计入有效评分。</p>'
             '<p>能力卡片的实测分差按每轮实际计分样本计算。每项主指标按量程折算到百分制，先在 benchmark 内等权平均，再在维度内等权平均。实测分差为本次得分减去基线得分。若两轮有效样本有变化，这个分差也会受到样本变化的影响。</p>'
             '<p>升降榜按可比指标计算。'
             '0–1 指标变化 0.01，或通过率变化 1 个百分点，均计为 1 个标准化点。维度内每项都可比时才给出综合变化。</p>'
             '</details></section>')
    return "".join(p)


def report_display_card(card):
    # Keep execution diagnostics in the scorecard for historical comparability.
    metrics = metric_lookup(card)
    benches = []
    for bench in card["benchmarks"]:
        issues = [item for item in bench["issues"] if not re.fullmatch(r"基础设施错误 \d+ 次", item)]
        status = bench["status"]
        if bench["id"] == "gaia":
            visible = [item for item in issues if not re.fullmatch(r"超时 \d+ 题", item)]
            if (visible != issues and not visible and status == "partial" and bench.get("n")
                    and metrics.get("gaia.accuracy", {}).get("value") is not None):
                status = "ok"
            issues = visible
        benches.append(dict(bench, issues=issues, status=status))
    def display_row(row, key):
        if row.get(key) == "覆盖不同":
            return dict(row, **{key: None})
        return row

    dimensions = [dict(dim, benchmarks=[display_row(b, "reason") for b in dim["benchmarks"]])
                  for dim in card["dimensions"]]
    return dict(card, benchmarks=benches, dimensions=dimensions,
                metrics=[display_row(m, "comparison_reason") for m in card["metrics"]])


def render_html(card):
    card = report_display_card(card)
    run = card.get("run") or {}
    benches, metrics = bench_lookup(card), metric_lookup(card)
    p = ['<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
         '<meta name="viewport" content="width=device-width, initial-scale=1"><title>trpc-agent-go Benchmark 评测报告</title>'
         '<style>%s</style></head><body><main class="wrap"><header><h1>trpc-agent-go Benchmark 评测报告</h1>' % CSS]
    if run.get("sample"):
        p.append('<p class="note sample-note">原型预览 · 模拟评测数据</p>')
    p.append('<div class="meta">')
    for label, record in (("本次", run), ("基线", card.get("previous_run"))):
        if record is None:
            continue
        fields = [record.get("framework_version") or record.get("framework_ref")]
        if record.get("build_num"):
            fields.append("#" + str(record["build_num"]))
        p.append('<span>%s <b>%s</b></span>' % (label, " · ".join(esc(s) for s in fields if s) or "—"))
    for label, value in (("模型", run.get("model")), ("benchmark commit", (run.get("benchmark_commit") or "")[:12]),
                         ("时间", run.get("time"))):
        if value:
            p.append('<span>%s <b>%s</b></span>' % (label, esc(value)))
    p.append('</div>')
    if card.get("baseline"):
        p.append('<p class="note">%s</p>' % esc(baseline_text(card["baseline"])))
    p.append('</header>')
    p.append(conclusion_section(card))
    p.append(overview_section(card, benches, metrics))
    p.append(case_change_section(card))
    for section, _ in SECTIONS:
        legend = "蓝条为本次原值，灰条为基线原值。" if card.get("previous_run") is not None else "蓝条为本次原值。"
        p.append('<section class="card"><h2>%s · 指标明细</h2><p class="legend">%s</p>' % (esc(section), legend))
        for dim in card["dimensions"]:
            if dim["section"] != section:
                continue
            p.append('<details class="detail-block" open><summary>%s</summary>' % esc(dim["label"]))
            for row in dim["benchmarks"]:
                bid = row["id"]
                ms = [m for m in card["metrics"] if m["bench"] == bid]
                p.append(benchmark_detail(card, row, benches[bid], ms))
            p.append('</details>')
        p.append('</section>')
    p.append('<section class="card" id="cost"><h2>效率与成本</h2>')
    efficiency = [m for m in card["metrics"] if m["kind"] == "efficiency"]
    if efficiency:
        p.append('<div class="scroll"><table><thead><tr><th>指标</th><th>基线</th><th>本次</th><th>变化</th></tr></thead><tbody>')
        for m in efficiency:
            p.append('<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>' %
                     (esc(m["label"]), esc(fmt(m["prev"], m["unit"])), esc(fmt(m["value"], m["unit"])),
                      delta_html(m["delta"], m["higher_is_better"], unit=m["unit"])))
        p.append('</tbody></table></div>')
    else:
        p.append('<p class="note">本次制品缺少效率指标。</p>')
    p.append('</section><footer>指标保留各评测的原始量纲，原始数据见 scorecard.json。</footer></main>')
    return "".join(p) + DETAIL_DIALOG + "</body></html>"


def render_markdown(card):
    card = report_display_card(card)
    concl = conclusions(card)
    lines = ["# Benchmark 评测结论：%s" % concl["verdict"], ""]
    lines += ["- " + x for x in concl["lines"]]
    if card.get("previous_run") is not None:
        lines += ["", "## 维度变化", "", "| 能力维度 | 变化（标准化点） | 可比 benchmark |",
                  "|---|---:|---:|"]
        for dim in card["dimensions"]:
            delta = dim["delta"]
            lines.append("| %s | %s | %d/%d |" %
                         (dim["label"], "%+.1f" % delta if delta is not None else "—",
                          dim["comparable"], len(dim["benchmarks"])))
    for section, capabilities in SECTIONS:
        lines += ["", "## " + section, "", "| 能力 / Benchmark | 状态 | 已运行 | 有效评分 | 主指标 | 本次 | 上次 | 实测变化 |",
                  "|---|---|---|---|---|---:|---:|---:|"]
        for cid, label in capabilities:
            for b in card["benchmarks"]:
                if b["capability"] != cid:
                    continue
                heads = [m for m in card["metrics"] if m["bench"] == b["id"] and m["headline"]]
                for m in heads or [None]:
                    cells = [label + " / " + b["label"], result_status(b), count_text(b, False), count_text(b, True)]
                    cells += [m["label"], metric_value(m), metric_value(m, True), metric_change(m)] if m else ["—"] * 4
                    lines.append("| " + " | ".join(cells) + " |")
    cases = agent_case_details(card)
    if cases:
        lines += ["", "## Agent 用例结果", "", "| 分组 | 用例 | 本次结果 | 失败类型 | 原因 |", "|---|---|---|---|---|"]
        for fields in cases:
            cells = [esc(item).replace("|", "&#124;").replace("\n", " ") for item in fields]
            lines.append("| " + " | ".join(cells) + " |")
    for title, headings, rows in skillcraft_tables(card, bench_lookup(card).get("skillcraft", {})):
        lines += ["", "## SkillCraft " + title, "", "| " + " | ".join(headings) + " |",
                  "|" + "---|" * len(headings)]
        for fields in rows:
            lines.append("| " + " | ".join(esc(v).replace("|", "&#124;").replace("\n", " ") for v in fields) + " |")
    return "\n".join(lines) + "\n"


def load_baseline(path, requested, meta):
    """Validate the downloaded artifact before attributing it to a build."""
    requested = requested.strip() if requested is not None else None
    mode = "specified" if requested else ("file" if requested is None else "last_success")
    info = {"mode": mode, "requested_build": requested or None, "candidate_build": None,
            "used_build": None, "reason": None}
    def reject(reason):
        info["reason"] = reason
        return None, info

    if requested and not re.fullmatch(r"[1-9][0-9]*", requested):
        info["requested_build"] = None
        return reject("请输入正整数构建号，例如 68。")
    if requested and requested == str(meta.get("build_num")):
        return reject("指定的是本次构建自身。")
    if not path or not Path(path).is_file():
        if mode == "specified":
            return reject("指定构建的下载步骤未取得 scorecard.json，详见 Collect specified baseline scorecard 的日志。")
        if mode == "last_success":
            return reject("最近成功构建的下载步骤未取得 scorecard.json，详见 Collect previous successful scorecard 的日志。")
        return reject("未提供历史评分卡文件。")
    try:
        candidate = json.loads(Path(path).read_text(encoding="utf-8"))
    except (ValueError, OSError) as error:
        return reject("历史评分卡读取失败（%s）。" % type(error).__name__)
    if not isinstance(candidate, dict) or candidate.get("schema") != 2 or not isinstance(candidate.get("run"), dict):
        return reject("历史评分卡格式不兼容，需要 schema 2 和 run 信息。")
    run = candidate["run"]
    number = str(run.get("build_num", ""))
    if re.fullmatch(r"[1-9][0-9]*", number):
        info["candidate_build"] = number
    elif mode != "file":
        return reject("评分卡缺少有效的来源构建号。")
    if requested and number != requested:
        return reject("下载的评分卡来自 #%s，与指定构建号不一致。" % number)
    if number and number == str(meta.get("build_num")):
        return reject("下载的评分卡来自本次构建自身。")
    different = [label for key, label in (("model", "模型"), ("benchmark_commit", "benchmark 提交"),
                                           ("gaia_dataset", "GAIA 数据集"))
                 if meta.get(key) and run.get(key) != meta[key]]
    if different:
        return reject("历史评分卡与本次的%s不匹配。" % "、".join(different))
    try:
        metric_lookup(candidate)
        bench_lookup(candidate)
        if "case_outcomes" not in candidate:
            recover_legacy_cases(candidate, Path(path).parent)
    except (ValueError, KeyError, TypeError, AttributeError):
        return reject("历史评分卡的指标或 benchmark 明细格式无效。")
    info["used_build"] = info["candidate_build"]
    return candidate, info


def baseline_text(info):
    source = {"specified": "指定构建", "last_success": "最近成功构建", "file": "历史评分卡"}[info["mode"]]
    if info["reason"]:
        number = info["requested_build"] or info["candidate_build"]
        label = source + (" #%s" % number if number else "")
        return "本次无基线（%s）。%s" % (label, info["reason"])
    return "对比基线：%s（%s）。" % ("#" + info["used_build"] if info["used_build"] else "已载入", source)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--results-dir", required=True)
    ap.add_argument("--baseline-build", help="Requested build number; empty selects the last successful build")
    ap.add_argument("--previous", help="scorecard.json of the previous build")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--gate-mode", choices=("observe",), default="observe")
    ap.add_argument("--threshold", type=float, default=2.0, help="score change (0-100) treated as significant")
    ap.add_argument("--meta", action="append", default=[], help="KEY=VALUE run metadata")
    args = ap.parse_args(argv)

    meta = {}
    for item in args.meta:
        key, _, value = item.partition("=")
        meta[key] = value

    previous, baseline = load_baseline(args.previous, args.baseline_build, meta)
    try:
        card = build_scorecard(args.results_dir, previous, meta, args.threshold)
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
        if previous is None:
            raise
        card = build_scorecard(args.results_dir, None, meta, args.threshold)
        baseline.update(used_build=None, reason="历史评分卡中的比较数据无效。")
    card["baseline"] = baseline
    card["conclusions"] = conclusions(card)
    card["gate"] = {"mode": args.gate_mode, "failures": []}
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "scorecard.json").write_text(json.dumps(card, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "report.html").write_text(render_html(card), encoding="utf-8")
    (out / "summary.md").write_text(render_markdown(card), encoding="utf-8")
    sys.stdout.write(render_markdown(card))
    return 0


if __name__ == "__main__":
    sys.exit(main())
