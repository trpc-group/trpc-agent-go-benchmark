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

    def bench(self, bid, label, capability, status, n=None, coverage=None, issues=None, note=None):
        if not self.active:
            return
        self.benchmarks.append({
            "id": bid,
            "label": label,
            "capability": capability,
            "status": status,
            "n": n,
            "coverage": coverage,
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


def coverage_status(ok):
    return "ok" if ok else "partial"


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
                n=total, coverage="%d/4 模式" % len(modes), issues=issues)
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
                coverage="%s 题 × %s 轮" % (ab.get("tasks"), ab.get("runs")))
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
                note=" · ".join(notes) if notes else None)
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
        c.score(bid, "avg_reward", label + " 平均奖励", d.get("avg_reward"), 1, "τ² 各领域平均奖励", headline=True, n=n)
        c.score(bid, "pass_hat_1", label + " pass^1", d.get("pass_hat_1"), 1, "τ² 各领域 pass^1", n=n)
        issues = []
        if d.get("missing_tasks"):
            issues.append("缺失 task %d 个" % len(d["missing_tasks"]))
        if d.get("termination_error"):
            issues.append("模拟报错 %d 次" % d["termination_error"])
        if d.get("infra_error_count"):
            issues.append("基础设施错误 %d 次" % d["infra_error_count"])
        c.bench(bid, label, "agent_task", coverage_status(d.get("coverage_ok")), n=n,
                coverage="%s/%s 次模拟" % (d.get("simulations"), d.get("expected_simulations")), issues=issues)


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
                coverage="%s/%s QA" % (n, d.get("expected_samples")), issues=issues)


def collect_memory(c):
    d = c.load("memory-final", "summary.json")
    if not d:
        c.bench("memory-locomo", "LoCoMo", "memory", "missing")
        return
    n = d.get("questions")
    c.score("memory-locomo", "f1", "LoCoMo 总体 F1", d.get("f1"), 1, "LoCoMo 总体", headline=True, n=n)
    c.score("memory-locomo", "bleu", "LoCoMo 总体 BLEU", d.get("bleu"), 1, "LoCoMo 总体")
    for cat, value in sorted((d.get("by_category") or {}).items()):
        c.score("memory-locomo", "f1_" + cat, LOCOMO_CATEGORY.get(cat, cat), value.get("f1"), 1,
                "LoCoMo 按题型 F1", n=value.get("count"))
    c.bench("memory-locomo", "LoCoMo", "memory", coverage_status(d.get("coverage_ok")), n=n,
            coverage="%s/%s 题" % (n, d.get("expected_questions")))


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
                coverage=coverage)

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
            c.eff(bid, "tokens_" + mode, label + " " + mode_label + " 平均 token",
                  agg.get("avg_total_tokens"), "tokens", False)
        c.eff(bid, "prompt_savings", label + " 摘要 prompt 节省",
              (d.get("summary") or {}).get("prompt_savings_vs_long"), "%", True)
        coverage = "%s/%s 题" % (d.get("cases"), d.get("expected_cases"))
        if suffix == "qmsum":
            coverage += " · %s/%s 场会议" % (d.get("meetings"), d.get("expected_meetings"))
        issues = ["case 报错 %d 次" % d["errors"]] if d.get("errors") else []
        c.bench(bid, label, "context", coverage_status(d.get("coverage_ok") and not issues and (d.get("summary") or {}).get("avg_f1") is not None),
                n=d.get("cases"), coverage=coverage, issues=issues)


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
    c.bench("skillcraft", "SkillCraft", "skill_evolution", coverage_status(d.get("coverage_ok")), n=n,
            coverage="%s/%s 题" % (n, d.get("expected_tasks")))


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
            coverage="%s 题（%s）" % (n, d.get("dataset") or "-"), issues=issues)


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
        m["prev_n"] = old.get("n")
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
    elif partial or regressions:
        verdict, level = "整体稳定，有局部问题需关注", "warn"
    elif exclusions:
        verdict, level = "部分指标无法对比", "warn"
    elif not has_prev:
        verdict, level = "首次记录", "warn"
    else:
        verdict, level = "整体稳定，无明显退化", "good"

    lines = []
    lines.append("共 %d 个 benchmark：%d 个完整，%d 个覆盖不全，%d 个失败，%d 个缺失。"
                 % (len(benches), len(ok), len(partial), len(failed), len(missing)))
    for reason, count in sorted(exclusions.items()):
        lines.append("%d 项指标%s，保留原值，不计入升降榜。" % (count, reason))
    if not has_prev:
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

STATUS_TEXT = {"ok": "完整", "partial": "覆盖不全", "failed": "失败", "missing": "缺失"}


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
    return [(groups.get(group, group), name, statuses[value]) for (name, group), value in rows.items()]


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
        return "%.3f" % value
    if unit == "百分点":
        return "%+.1f 个百分点" % value
    text = fmt(value, unit)
    passed, total = (m.get("prev_passed"), m.get("prev_n")) if previous else (m.get("passed"), m.get("n"))
    if passed is not None and total is not None:
        return "%s/%s · %s" % (passed, total, text)
    return text


def metric_change(m):
    if m.get("coverage_mismatch"):
        return m.get("comparison_reason") or "覆盖不同"
    if m["value"] is None or m["prev"] is None:
        return "—"
    if m["kind"] == "state":
        return "持平" if m["value"] == m["prev"] else "%s → %s" % (metric_value(m, True), metric_value(m))
    if m["unit"] in ("%", "百分点"):
        return "%+.1f 个百分点" % m["delta"]
    return ("%+.3f" if m["unit"] == "0–1" else "%+.1f") % m["delta"]


CSS = """
:root{--ink:#172e38;--muted:#526970;--line:#d7e1e3;--teal:#096c63;--up:#096849;--down:#ab3e35;--bg:#f1f5f4;--mono:ui-monospace,Menlo,Consolas,monospace}
*{box-sizing:border-box} body{margin:0;color:var(--ink);background:var(--bg);font:15px/1.55 Inter,"Noto Sans CJK SC","Microsoft YaHei",sans-serif}
a{color:var(--teal);text-underline-offset:3px}a:focus-visible,button:focus-visible,summary:focus-visible{outline:3px solid #248b83;outline-offset:3px}
header{background:#153b40;border-bottom:4px solid #70cdac;color:#fff}.head,main{max-width:1280px;margin:auto;padding:0 32px}.head{padding-top:19px;padding-bottom:20px}
.project{font:600 14px var(--mono)}.project:before{content:"";display:inline-block;width:8px;height:8px;border-radius:2px;background:#86dbba;margin-right:9px}
.tag{float:right;padding:2px 9px;border:1px solid #779b98;border-radius:14px;font-size:12px}.head h1{font-size:clamp(26px,3vw,38px);line-height:1.25;margin:15px 0 10px}
.meta{color:#c5dddd;display:flex;gap:6px 18px;flex-wrap:wrap;font-size:13px}.meta b{color:white}.tabs{display:flex;gap:20px;flex-wrap:wrap;padding:12px 0;border-bottom:1px solid var(--line);font-size:14px}.tabs a{text-decoration:none;font-weight:650}
.stats{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin-top:16px}.stat,.card{border:1px solid var(--line);background:#fff;border-radius:9px}
.stat{padding:11px 16px;overflow-wrap:anywhere}.stat small{display:block;color:var(--muted)}.stat strong{font:650 22px var(--mono);margin-right:8px}.stat a{text-decoration:none}
.card{margin:15px 0;padding:18px 20px}.card h2{font-size:21px;margin:0 0 5px}.card h3{font-size:16px;margin:16px 0 6px}.note,small{color:var(--muted);font-size:12px}.note{margin:4px 0}.up{color:var(--up)}.down{color:var(--down)}.flat{color:var(--muted)}.num{font-family:var(--mono);font-variant-numeric:tabular-nums}
.group{background:#eaf3f1;color:#215f52;padding:5px 10px}.dimension{display:grid;grid-template-columns:minmax(140px,1.2fr) minmax(0,3.6fr) minmax(120px,1fr);gap:15px;padding:10px 4px;border-bottom:1px solid var(--line);align-items:center}
.dimension h4{font-size:14px;margin:0 0 2px}.dimension .aggregate{font:650 20px var(--mono)}.dimension small{display:block}.signal a{font-size:13px}
.plotrow{display:grid;grid-template-columns:minmax(98px,1.05fr) minmax(60px,2fr) minmax(70px,.8fr);align-items:center;gap:9px;min-height:26px;padding:2px 0;color:var(--ink);text-decoration:none;font-size:13px}
.plotrow:hover{background:#f2f7f5}.plotrow .reading{text-align:right;font-variant-numeric:tabular-nums}.track{position:relative;display:block;height:14px;background:linear-gradient(to right,transparent calc(50% - 1px),#8da4a4 0,#8da4a4 calc(50% + 1px),transparent 0);border-bottom:1px solid #e7eeee}
.track.positive{background:none;border-left:1px solid #8da4a4}.track i{position:absolute;height:8px;top:3px;background:#25916d;border-radius:2px}.track i.negative{background:#cd6a60}.track i.raw{background:#367a98}
.legend{font-size:12px;color:var(--muted);margin:7px 0}.dot{display:inline-block;width:9px;height:9px;background:#25916d;border-radius:2px;margin-right:4px}.dot.red{background:#cd6a60;margin-left:12px}
.scroll{overflow-x:auto}.scroll table{min-width:480px}table{width:100%;border-collapse:collapse;text-align:left;font-size:13px}th,td{padding:7px 10px;border-top:1px solid #e1e9e8;vertical-align:top}th{background:#f6f9f8;font-size:12px;color:var(--muted)}
.detail-table{table-layout:fixed}.detail-table th:first-child{width:32%}.native-bar{position:relative;display:block;height:5px;background:#edf1f1;margin-top:5px}.native-bar.signed:before{content:"";position:absolute;left:50%;height:7px;top:-1px;border-left:1px solid #667f82}.native-bar i{height:5px;background:#397f98;position:absolute}.native-bar .prior{background:#98aaac}
.st{display:inline-block;font-size:12px;padding:1px 7px;border-radius:5px;background:#e7f4ed;color:var(--up)}.st.partial,.st.warn{background:#fff2d8;color:#835400}.st.failed,.st.missing,.st.bad{background:#fcebe8;color:#98382e}
summary{cursor:pointer;font-weight:600}details{margin:10px 0}.cols{display:grid;grid-template-columns:1fr 1fr;gap:12px}.mini{padding-left:20px;margin:4px 0}
article{border-top:1px solid var(--line);padding:9px 0 11px;overflow-wrap:anywhere}article h3{margin:4px 0!important}article h4{margin:11px 0 5px}
dialog{width:min(780px,95vw);max-height:86vh;padding:16px 22px;border:1px solid var(--line);border-radius:10px;color:var(--ink);box-shadow:0 12px 60px #20373d45}dialog:not([open]){display:none}dialog::backdrop{background:#173c4180}
dialog button{float:right;position:sticky;top:0;border:1px solid var(--line);background:white;border-radius:6px;font:inherit;padding:3px 9px;cursor:pointer}dialog article{border:0}dialog article h3{padding-right:60px}footer{color:var(--muted);margin:16px 0 28px;font-size:12px}
@media(max-width:850px){.dimension{grid-template-columns:minmax(105px,1fr) minmax(0,3fr)}.signal{grid-column:2}.signal:empty{display:none}}
@media(max-width:600px){.head,main{padding-left:13px;padding-right:13px}.stats{gap:5px}.stat{padding:8px}.stat strong{display:block;font-size:17px}.stat .caption{font-size:11px}
.card{padding:13px 12px}.dimension{display:block}.dimension .aggregate{margin-right:6px}.dimension small{display:inline}.signal{margin-top:3px}.plotrow{grid-template-columns:minmax(80px,1.1fr) minmax(55px,1.1fr) minmax(65px,.8fr);gap:5px}
.cols{grid-template-columns:1fr}.tabs{gap:8px 13px}dialog{padding:12px}.meta{gap:5px 12px}}
@media print{body{background:white}.tabs,dialog{display:none}.card,.stat{box-shadow:none}a{color:inherit}.track{-webkit-print-color-adjust:exact;print-color-adjust:exact}}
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


def signed_points(value):
    if value is None:
        return "—"
    return "%+.1f" % value if abs(value) >= .05 else "0.0"


def direction(value):
    if value is None or abs(value) < .05:
        return "flat"
    return "up" if value > 0 else "down"


def bench_link(bid, text):
    return '<a href="#bench-%s" data-bench>%s</a>' % (esc(bid), esc(text))


def status_badge(bench):
    return '<span class="st %s">%s</span>' % (esc(bench["status"]), esc(STATUS_TEXT[bench["status"]]))


def plot_row(bid, label, reading, value, limit, centered, raw=False):
    """Bars share a zero and scale for deltas, and use the metric range for raw values."""
    fill = ""
    if value is not None and value != 0:
        width = min(1.0, abs(value) / limit) * (50 if centered else 100)
        left = ((50 - width if value < 0 else 50) if centered else 0)
        color = "raw" if raw else ("negative" if value < 0 else "")
        fill = '<i class="%s" style="left:%.4f%%;width:%.4f%%"></i>' % (color, left, width)
    return ('<a class="plotrow" href="#bench-%s" data-bench><span>%s</span>'
            '<span aria-hidden="true" class="track %s">%s</span><b class="reading %s">%s</b></a>' %
            (esc(bid), esc(label), "" if centered else "positive", fill,
             "flat" if raw else direction(value), esc(reading)))


def dimension_signal(dimension, metrics, benches, groups):
    """Surface evidence hidden by the average, in priority order."""
    rows = dimension["benchmarks"]
    for row in rows:
        if row["reason"] and row["reason"] != "无基线":
            return bench_link(row["id"], row["label"] + " · " + row["reason"])
    for row in rows:
        relevant = [g for key, g in groups.items() if key.split(".")[0] == row["id"]]
        count = sum(len(g.get("new_fail", [])) for g in relevant)
        if count:
            return bench_link(row["id"], "%s · 新增失败 %d 条" % (row["label"], count))
    for row in rows:
        b = benches[row["id"]]
        if b.get("issues") or b["status"] != "ok":
            return bench_link(b["id"], "%s · %s" % (b["label"], (b.get("issues") or [STATUS_TEXT[b["status"]]])[0]))
    changes = [(row["id"], m) for row in rows for m in metrics.values()
               if m["bench"] == row["id"] and m["kind"] == "score" and m.get("delta") is not None]
    if changes:
        bid, m = min(changes, key=lambda item: item[1]["delta"] / item[1]["scale"])
        if m["delta"] < 0:
            return bench_link(bid, "%s %s" % (m["label"], metric_change(m)))
    return ""


def overview_chart(card):
    dimensions = card["dimensions"]
    metrics, benches = metric_lookup(card), bench_lookup(card)
    comparison = card.get("previous_run") is not None
    bs = [b for d in dimensions for b in d["benchmarks"]]
    comparable = [b for b in bs if b["delta"] is not None]
    # A single shared domain keeps bar lengths comparable between sections.
    limit = max([1] + [int(math.ceil(abs(b["delta"]))) for b in comparable])
    p = ['<div class="stats">']
    if comparison:
        p.append('<div class="stat"><small>可比 benchmark</small><strong>%d / %d</strong></div>' %
                 (len(comparable), len(bs)))
        worst = min(comparable, key=lambda b: b["delta"]) if comparable else None
        p.append('<div class="stat"><small>最大退化</small>')
        if worst and worst["delta"] < 0:
            p.append('<strong class="down">%s</strong>%s' %
                     (signed_points(worst["delta"]), bench_link(worst["id"], worst["label"])))
        else:
            p.append("无可比项" if not comparable else "可比项均持平或提升")
        p.append('</div><div class="stat"><small>未纳入比较</small><strong>%d</strong><span class="caption">项 benchmark</span></div>' %
                 (len(bs) - len(comparable)))
    else:
        for title, value, caption in (("评测完整", sum(b["status"] == "ok" for b in benches.values()), "/ %d 项" % len(bs)),
                                      ("能力维度", len(dimensions), "个维度"), ("历史基线", "—", "仅展示当次指标")):
            p.append('<div class="stat"><small>%s</small><strong>%s</strong><span class="caption">%s</span></div>' %
                     (title, value, caption))
    p.append('</div><section class="card" id="overview"><h2>能力总览</h2>')
    if comparison:
        p.append('<p class="note">每根柱代表一个 benchmark 相对基线的变化。点击柱子可查看原始指标、覆盖量和用例明细。</p>'
                 '<div class="legend"><span class="dot red"></span>左侧退化　<span class="dot"></span>右侧提升　'
                 '共用刻度 −%d 至 +%d 标准化点，中心线为 0。</div>' % (limit, limit))
    else:
        p.append('<p class="note">本次没有可用基线。蓝柱为各 benchmark 的当次主指标，长度按本指标量程换算，柱旁标注实测值。</p>')
    section = None
    for d in dimensions:
        if d["section"] != section:
            section = d["section"]
            p.append('<h3 class="group">%s</h3>' % esc(section))
        p.append('<div class="dimension"><div><h4>%s</h4>' % esc(d["label"]))
        if comparison:
            p.append('<b class="aggregate %s">%s</b><small>%d/%d 项可比</small>' %
                     (direction(d["delta"]), signed_points(d["delta"]), d["comparable"], len(d["benchmarks"])))
        else:
            p.append('<small>%d 项评测</small>' % len(d["benchmarks"]))
        p.append('</div><div>')
        for b in d["benchmarks"]:
            if comparison:
                p.append(plot_row(b["id"], b["label"], b["reason"] or signed_points(b["delta"]),
                                  b["delta"], limit, True))
                continue
            current = [metrics[mid] for mid in b["metrics"] if mid in metrics and metrics[mid]["value"] is not None]
            if not current:
                p.append(plot_row(b["id"], b["label"], "无当次主指标", None, 1, False, raw=True))
            for m in current:
                label = b["label"] + " · " + m["label"]
                number = metric_value(m)
                if m["unit"] == "0–1":
                    number += " / 1"
                p.append(plot_row(b["id"], label, number, m["value"], m["scale"],
                                  m["unit"] == "百分点" or m["value"] < 0, raw=True))
        signal = dimension_signal(d, metrics, benches, card["case_comparison"]["groups"])
        p.append('</div><div class="signal">%s</div></div>' % signal)
    p.append('<details><summary>计算口径与覆盖规则</summary><p>首先将每个主指标的变化量按原量程换算为标准化点，'
             '0–1 指标相差 0.01 相当于 1 点，通过率相差 1 个百分点也相当于 1 点。先在每个 benchmark 内等权平均主指标变化，'
             '再在能力维度内等权平均各 benchmark 的变化。各项均可比时显示维度变化。</p>'
             '<p>所有原始指标、覆盖量和可用的逐用例结果均可在 benchmark 明细中查看。</p></details></section>')
    return "".join(p)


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
        p.append(' · 共同样本通过率变化 %s 个百分点' % signed_points(delta))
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
        p.append('<p class="note">按同一用例、模式和轮次配对。点击名称查看用例 ID、基础设施错误排除情况和覆盖量。</p>')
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
    notes = [bench.get("coverage"), bench.get("note")] + bench["issues"]
    if row["reason"] and card.get("previous_run") is not None:
        notes.append("未纳入维度比较：" + row["reason"])
    p.extend('<p class="note">%s</p>' % esc(item) for item in notes if item)
    ms = [m for m in metrics if m["kind"] != "efficiency"]
    if ms:
        p.append('<p class="note">灰柱为基线，蓝柱为本次。每行使用该指标自身的量程。</p>'
                 '<div class="scroll"><table class="detail-table"><thead><tr><th>指标 / 单位</th><th>基线</th><th>本次</th><th>变化</th></tr></thead><tbody>')
        for m in ms:
            label = '%s <small>%s%s</small>' % (esc(m["label"]), esc(m["unit"]),
                                                ' · 主指标' if m["id"] in row["metrics"] else '')
            p.append('<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>' %
                     (label, detail_value(m, True), detail_value(m, False), esc(metric_change(m))))
        p.append('</tbody></table></div>')
    if bench["id"] == "anthropic_skills":
        agent = agent_case_details(card)
        if agent:
            p.append('<h4>Agent 用例结果</h4><div class="scroll"><table><thead><tr><th>分组</th><th>用例</th><th>本次结果</th></tr></thead><tbody>')
            for group, name, outcome in agent:
                p.append('<tr><td>%s</td><td>%s</td><td>%s</td></tr>' % (esc(group), esc(name), esc(outcome)))
            p.append('</tbody></table></div>')
    groups = [(key, group) for key, group in card["case_comparison"]["groups"].items()
              if key.split(".")[0] == bench["id"]]
    if groups:
        p.append('<h4>用例变化</h4>')
        p.extend(case_details(key, group) for key, group in groups)
    elif card.get("previous_run") is not None:
        p.append('<p class="note">此评测缺少可配对的逐用例通过判定。</p>')
    return "".join(p) + '</article>'


def render_html(card):
    run = card.get("run") or {}
    prev = card.get("previous_run")
    metrics, benches = metric_lookup(card), bench_lookup(card)
    conclusion = card["conclusions"]
    def run_label(record):
        return " · ".join(str(s) for s in (record.get("framework_version") or record.get("framework_ref"),
                                             "#" + str(record["build_num"]) if record.get("build_num") else None) if s) or "未记录版本"
    p = ['<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
         '<title>trpc-agent-go Benchmark 评测报告</title><style>%s</style></head><body><header><div class="head">' % CSS,
         '<span class="project">trpc-agent-go</span>']
    if run.get("sample"):
        p.append('<span class="tag">模拟评测数据</span>')
    p.append('<h1>%s</h1><div class="meta">' % ("框架版本评测对比" if prev is not None else "框架能力评测"))
    if prev is not None:
        p.append('<span>基线 <b>%s</b></span>' % esc(run_label(prev)))
    p.append('<span>本次 <b>%s</b></span>' % esc(run_label(run)))
    for label, value in (("模型", run.get("model")), ("benchmark commit", (run.get("benchmark_commit") or "")[:12]),
                         ("时间", run.get("time"))):
        if value:
            p.append('<span>%s %s</span>' % (label, esc(value)))
    p.append('</div></div></header><main><nav class="tabs" aria-label="报告章节"><a href="#overview">能力总览</a>'
             '<a href="#conclusion">评测结论</a>')
    if prev is not None:
        p.append('<a href="#case-changes">用例变化</a>')
    p.append('<a href="#cost">效率与成本</a><a href="#benchmarks">指标明细</a></nav>')
    p.append(overview_chart(card))
    p.append('<section class="card" id="conclusion"><h2>评测结论</h2><span class="st %s">%s</span><ul class="mini">' %
             (esc(conclusion["level"]), esc(conclusion["verdict"])))
    p.extend('<li>%s</li>' % esc(line) for line in conclusion["lines"])
    p.append('</ul>')
    if prev is not None:
        p.append('<div class="cols">')
        for title, keys in (("值得复核的下降", conclusion["regressions"]), ("值得关注的提升", conclusion["improvements"])):
            p.append('<div><h3>%s</h3><ul class="mini">' % title)
            for key in keys:
                m = metrics[key]
                label = "%s · %s" % (benches[m["bench"]]["label"], m["label"])
                sample = " · n=%s" % m["n"] if m.get("n") is not None and m["n"] < SMALL_SAMPLE else ""
                p.append('<li>%s　%s → %s（%s%s）</li>' %
                         (bench_link(m["bench"], label), esc(metric_value(m, True)), esc(metric_value(m)),
                          esc(metric_change(m)), esc(sample)))
            p.append(('' if keys else '<li>无</li>') + '</ul></div>')
        p.append('</div>')
    if conclusion["problems"]:
        p.append('<h3>需要处理</h3><ul class="mini">')
        for bid in conclusion["problems"]:
            b = benches[bid]
            p.append('<li>%s · %s</li>' % (bench_link(bid, b["label"]), esc("；".join(b["issues"]) or STATUS_TEXT[b["status"]])))
        p.append('</ul>')
    p.append('</section>')
    p.append(case_change_section(card))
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
    p.append('</section><section class="card" id="benchmarks"><h2>各 benchmark 指标与用例</h2>')
    for d in card["dimensions"]:
        p.append('<h3 class="group">%s · %s</h3>' % (esc(d["section"]), esc(d["label"])))
        for row in d["benchmarks"]:
            bid = row["id"]
            ms = [m for m in card["metrics"] if m["bench"] == bid]
            p.append(benchmark_detail(card, row, benches[bid], ms))
    p.append('</section><footer>原始数据见本次构建归档的 scorecard.json。</footer></main>')
    return "".join(p) + DETAIL_DIALOG + "</body></html>"


def render_markdown(card):
    concl = card["conclusions"]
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
        lines += ["", "## " + section, "", "| 能力 / Benchmark | 状态 | 主指标 | 本次 | 上次 | 变化 |",
                  "|---|---|---|---:|---:|---:|"]
        for cid, label in capabilities:
            for b in card["benchmarks"]:
                if b["capability"] != cid:
                    continue
                heads = [m for m in card["metrics"] if m["bench"] == b["id"] and m["headline"]]
                for m in heads or [None]:
                    cells = [label + " / " + b["label"], STATUS_TEXT[b["status"]]]
                    cells += [m["label"], metric_value(m), metric_value(m, True), metric_change(m)] if m else ["—"] * 4
                    lines.append("| " + " | ".join(cells) + " |")
    cases = agent_case_details(card)
    if cases:
        lines += ["", "## Agent 用例结果", "", "| 分组 | 用例 | 本次结果 |", "|---|---|---|"]
        for group, name, state in cases:
            lines.append("| %s | %s | %s |" % (group, name.replace("|", "\\|"), state))
    return "\n".join(lines) + "\n"


def read_gate_results(results_dir):
    failures = []
    for stems in SOURCES.values():
        for stem in stems:
            try:
                with zipfile.ZipFile(str(Path(results_dir) / (stem + ".zip"))) as archive:
                    entry = archive.getinfo("gate.json")
                    if entry.file_size > 128 * 1024:
                        raise ValueError("gate.json too large")
                    result = json.loads(archive.read(entry).decode("utf-8"))
                reasons = result["failures"]
                if (result["mode"] != "enforce" or not isinstance(reasons, list)
                        or not all(isinstance(r, str) and r for r in reasons)):
                    raise ValueError("invalid gate result")
                failures.extend("%s · %s" % (stem, reason) for reason in reasons)
            except (OSError, KeyError, ValueError, TypeError, EOFError, RuntimeError,
                    zipfile.BadZipFile, zlib.error) as error:
                failures.append("%s · 缺少有效的本次门禁结果（%s）" % (stem, error))
    return failures


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--results-dir", required=True)
    ap.add_argument("--previous", help="scorecard.json of the previous build")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--gate-mode", choices=("observe", "enforce", "false"), default="observe")
    ap.add_argument("--threshold", type=float, default=2.0, help="score change (0-100) treated as significant")
    ap.add_argument("--meta", action="append", default=[], help="KEY=VALUE run metadata")
    args = ap.parse_args(argv)

    meta = {}
    for item in args.meta:
        key, _, value = item.partition("=")
        meta[key] = value

    previous = None
    if args.previous and Path(args.previous).exists():
        try:
            candidate = json.loads(Path(args.previous).read_text(encoding="utf-8"))
            if candidate.get("schema") == 2 and isinstance(candidate.get("run"), dict):
                prior = candidate["run"]
                if not any(meta.get(k) and prior.get(k) != meta[k]
                           for k in ("model", "benchmark_commit", "gaia_dataset")):
                    metric_lookup(candidate)
                    bench_lookup(candidate)
                    if "case_outcomes" not in candidate:
                        recover_legacy_cases(candidate, Path(args.previous).parent)
                    previous = candidate
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            print("Ignoring invalid historical scorecard: %s" % error, file=sys.stderr)

    card = build_scorecard(args.results_dir, previous, meta, args.threshold)
    failures = read_gate_results(args.results_dir) if args.gate_mode == "enforce" else []
    if args.gate_mode == "enforce":
        failures.extend("%s · %s" % (b["label"], STATUS_TEXT[b["status"]])
                        for b in card["benchmarks"] if b["status"] != "ok")
    card["gate"] = {"mode": args.gate_mode, "failures": failures}
    if args.gate_mode == "enforce":
        conclusions = card["conclusions"]
        if failures:
            conclusions.update(verdict="质量门禁未通过", level="bad")
            conclusions["lines"].extend(failures)
        else:
            conclusions["lines"].append("质量门禁通过。")
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "scorecard.json").write_text(json.dumps(card, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "report.html").write_text(render_html(card), encoding="utf-8")
    (out / "summary.md").write_text(render_markdown(card), encoding="utf-8")
    sys.stdout.write(render_markdown(card))
    return 0


if __name__ == "__main__":
    sys.exit(main())
