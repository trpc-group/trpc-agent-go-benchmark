import contextlib
import io
import json
import re
import tempfile
import unittest
import zipfile
from pathlib import Path

import build_report


class ReportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def archive(self, stem, data):
        with zipfile.ZipFile(str(self.root / (stem + ".zip")), "w") as archive:
            archive.writestr("summary.json", json.dumps(data))

    def tools(self, current):
        rates = (40, 75, 85, 90) if current else (40, 70, 80, 80)
        modes = {mode: {"total": 100, "passed": rate, "score": rate / 100}
                 for mode, rate in zip(("none", "keyword", "embedding", "dispatch"), rates)}
        cases = [["case-%d" % index, "doc", index < (6 if current else 7)]
                 for index in range(8)]
        self.archive("go-benchmarks-report", {
            "benchmarks": {
                "toolsearch": {"modes": modes},
                "activationbench": {"static_pass_rate": .8 if current else .75,
                                    "dynamic_pass_rate": .85 if current else .75,
                                    "tasks": 20, "runs": 1},
                "anthropic_skills": {"tool_suite": "passed", "agent_execution": "completed",
                                     "agent_suite": "failed"},
            }, "case_outcomes": {"anthropic_skills.agent_suite": cases},
        })

    def card(self, previous=None):
        return build_report.build_scorecard(self.root, previous, {"model": "test"}, 2.0)

    def dimension(self, card, dim):
        return next(d for d in card["dimensions"] if d["id"] == dim)

    def capability_card(self, card, dim):
        html = build_report.render_html(card)
        return html.split('<a class="cap" href="#cap-%s">' % dim, 1)[1].split('</a>', 1)[0]

    def test_conclusion_counts_scores_and_case_verdicts_only(self):
        for state, outcomes, expected in [
            ("missing", [], 0), ("completed", [], 0), ("error", [None], 0),
            ("completed", [False] * 25, 1), ("error", [None, False], 1),
        ]:
            with self.subTest(state=state, outcomes=outcomes):
                self.archive("go-benchmarks-report", {
                    "benchmarks": {"anthropic_skills": {"tool_suite": "missing", "agent_execution": state}},
                    "case_outcomes": {"anthropic_skills.agent_suite": [
                        [str(i), "doc", verdict] for i, verdict in enumerate(outcomes)]}})
                card = self.card()
                conclusion = build_report.conclusion_section(card)
                self.assertIn("有 %d/14 项评测取得成绩" % expected, conclusion)
                self.assertEqual("Anthropic Skills" in conclusion, expected == 0)
                if len(outcomes) == 25:
                    self.assertEqual(build_report.metric_lookup(card)["anthropic_skills.agent_pass_rate"]["value"], 0)

    def test_dimension_card_shows_scores_without_delta_on_revision_or_scale_change(self):
        def gaia(accuracy, revision, baseline=None):
            with zipfile.ZipFile(str(self.root / "gaia.zip"), "w") as z:
                z.writestr("gaia/report.json", json.dumps({"total": 4, "accuracy": accuracy}))
            return build_report.build_scorecard(self.root, baseline, {"gaia_commit": revision}, 2)

        baseline = gaia(50, "revision-a")
        for revision in ("revision-b", "revision-a"):
            with self.subTest(revision=revision):
                if revision == "revision-a":
                    build_report.metric_lookup(baseline)["gaia.accuracy"].update(value=.5, scale=1)
                card = gaia(75, revision, baseline)
                overview = self.capability_card(card, "reasoning")
                self.assertIn("本次</small> 75.00", overview)
                self.assertIn("基线 50.00", overview)
                self.assertIn("数据版本或评分口径不一致，本次不计算分差", overview)
                self.assertNotIn("实测分差", overview)
                self.assertIsNone(self.dimension(card, "reasoning")["delta"])

    def test_explicit_baseline_identity_and_compatibility(self):
        path = self.root / "previous.json"
        meta = {"build_num": "69", "model": "test"}
        previous = self.card()
        previous["run"]["build_num"] = "68"
        path.write_text(json.dumps(previous))
        for requested, mode in [("", "last_success"), (" 68 ", "specified")]:
            old, info = build_report.load_baseline(path, requested, meta)
            self.assertEqual(old["run"]["build_num"], "68")
            self.assertEqual((info["mode"], info["used_build"]), (mode, "68"))
        for requested, reason in [("67", "不一致"), ("69", "自身"), ("oops", "正整数")]:
            old, info = build_report.load_baseline(path, requested, meta)
            self.assertIsNone(old)
            self.assertIn(reason, info["reason"])
        old, info = build_report.load_baseline(path, "68", dict(meta, model="different"))
        self.assertIsNone(old)
        self.assertIn("模型", info["reason"])
        self.assertIn("#68", build_report.baseline_text(info))
        path.write_text("{")
        self.assertIn("读取失败", build_report.load_baseline(path, "", meta)[1]["reason"])
        path.unlink()
        for requested, source in [("", "最近成功构建"), ("68", "指定构建")]:
            old, info = build_report.load_baseline(path, requested, meta)
            self.assertIsNone(old)
            self.assertIn(source, info["reason"])

    def test_each_benchmark_has_one_vote_including_regressions(self):
        self.tools(False)
        baseline = self.card()
        self.tools(True)
        # An archived baseline predating the new visualization.
        del baseline["dimensions"]
        result = self.card(baseline)
        dim = self.dimension(result, "tool_use")
        benchmarks = {b["id"]: b for b in dim["benchmarks"]}
        self.assertAlmostEqual(benchmarks["toolsearch"]["delta"], 5)
        self.assertAlmostEqual(benchmarks["activationbench"]["delta"], 7.5)
        self.assertAlmostEqual(benchmarks["anthropic_skills"]["delta"], -12.5)
        self.assertAlmostEqual(dim["delta"], 0)
        changes = result["case_comparison"]["groups"]["anthropic_skills.agent_suite"]
        self.assertIn(("case-6", "doc"), changes["new_fail"])
        # Charts also need to work in a build viewer with scripting disabled.
        rendered = build_report.render_html(result)
        self.assertEqual(re.search(r"<h2[^>]*>(.*?)</h2>", rendered).group(1), "报告结论")
        self.assertNotIn('<h2>评测结论</h2>', rendered)
        self.assertNotIn('id="conclusion"', rendered)
        self.assertNotIn("此评测缺少可配对的逐用例通过判定", rendered)
        chart_links = re.findall(r'<a\b(?=[^>]*class="delta-column")[^>]*href="#(bench-[^"]+)"',
                                 rendered)
        self.assertCountEqual(chart_links, ["bench-" + b["id"] for b in result["benchmarks"]])
        for target in chart_links:
            self.assertIn('id="%s"' % target, rendered)
        self.assertIn("ToolSearch · 基线 67.5 · 本次 72.5", rendered)
        self.assertIn('class="bar-slot prior"', rendered)
        self.assertIn('class="bar-slot current"', rendered)
        self.assertIn('新增失败', rendered)
        self.assertIn("case-6", rendered)

    def test_runs_scores_and_wrong_answers_are_distinct(self):
        self.tools(True)
        self.archive("tau-airline-final", {
            "simulations": 3, "expected_simulations": 3, "valid_simulations": 2,
            "avg_reward": .5, "pass_hat_1": 1 / 3, "coverage_ok": True, "error_count": 1})
        card = self.card()
        tau = build_report.bench_lookup(card)["tau-airline"]
        self.assertEqual(tau["scoring_status"], "partial")
        self.assertEqual(tau["error_count"], 1)
        self.assertEqual(build_report.metric_lookup(card)["tau-airline.avg_reward"]["n"], 2)
        self.assertEqual(build_report.metric_lookup(card)["tau-airline.pass_hat_1"]["n"], 3)
        agent = build_report.bench_lookup(card)["anthropic_skills"]
        self.assertEqual(agent["scoring_status"], "complete")
        self.assertEqual(agent["counts"][0]["graded_count"], 8)
        for output in (build_report.render_html(card), build_report.render_markdown(card)):
            for value in ("3/3 次", "2/3 次", "0.500（分母 2 次）", "部分有效"):
                self.assertIn(value, output)

    def test_legacy_reward_denominator_stays_unknown(self):
        self.archive("tau-final", {"simulations": 2, "expected_simulations": 2,
                                   "coverage_ok": True, "avg_reward": .5, "infra_error_count": 1})
        card = self.card()
        self.assertIsNone(build_report.metric_lookup(card)["tau-retail.avg_reward"]["n"])
        self.assertIn("0.500（分母未记录）", build_report.render_markdown(card))

    def test_agent_failures_keep_reasons_in_scorecard_html_and_markdown(self):
        reason = "missing <output> | result"
        failures = [
            {"name": "pdf", "group": "doc", "failure_type": "assertion_failure", "reason": reason},
            {"name": "deck", "group": "composed", "failure_type": "execution_error", "reason": "workspace unavailable"},
        ]
        self.archive("go-benchmarks-report", {
            "benchmarks": {"anthropic_skills": {"tool_suite": "passed", "agent_execution": "error",
                                               "agent_suite": "error", "agent_case_failures": failures}},
            "case_outcomes": {"anthropic_skills.agent_suite": [
                ["pdf", "doc", False], ["deck", "composed", None], ["deck", "doc", True]]},
        })
        card = self.card()
        self.assertEqual(build_report.bench_lookup(card)["anthropic_skills"]["case_failures"], failures)
        html, md = build_report.render_html(card), build_report.render_markdown(card)
        self.assertIn("missing &lt;output&gt; | result", html)
        self.assertIn("| 文档 | pdf | 未通过 | 用例未达预期 | missing &lt;output&gt; &#124; result |", md)
        self.assertIn("| 组合 | deck | 执行异常 | 执行异常 | workspace unavailable |", md)
        self.assertIn("| 文档 | deck | 通过 | — | — |", md)

    def test_skillcraft_grading_and_run_diagnostics_are_independent(self):
        counts = dict(passed_tasks=1, graded_tasks=2, ungraded_tasks=1, clean_graded_tasks=1,
                      agent_error_count=1, eval_error_count=1)
        rows = [["deck", "seed 1", True], ["deck", "seed 2", False], ["weather", "", None]]
        diagnostics = [{"task": "deck", "variant": "seed 1", "execution_issue": "tool_iteration_limit",
                        "eval_error": False},
                       {"task": "weather", "variant": "", "execution_issue": "", "eval_error": True}]
        self.archive("skillcraft-final", {
            "coverage_ok": True, "baseline_tasks": 3, "evolution_tasks": 3, "expected_tasks": 3,
            "arm_counts": dict(baseline=counts, evolution=counts),
            "case_diagnostics": dict(baseline=diagnostics, evolution=diagnostics),
            "case_outcomes": {"skillcraft.baseline_pass": rows, "skillcraft.evolution_pass": rows},
        })
        card = self.card()
        md = build_report.render_markdown(card)
        self.assertIn("| 基线组 | deck seed 1 | 通过 | 达到工具调用上限 | 正常 |", md)
        self.assertIn("| 进化组 | deck seed 2 | 未通过 | 正常 | 正常 |", md)
        self.assertIn("| 基线组 | weather | 未评分 | 正常 | 评分器异常 |", md)
        html = build_report.render_html(card)
        self.assertIn("部分用例缺少验收判定", html)
        self.assertIn("deck seed 1</td><td>通过</td><td>达到工具调用上限", html)

    def test_report_survives_malformed_case_diagnostics(self):
        self.archive("go-benchmarks-report", {
            "benchmarks": {"anthropic_skills": {
                "tool_suite": "passed", "agent_execution": "completed", "agent_suite": "failed",
                "agent_case_failures": [
                    {"name": "pdf", "reason": "unmatched reason"}, None,
                    {"name": "deck", "group": "doc", "reason": "missing slide"},
                    {"name": "pdf", "group": "doc", "failure_type": [], "reason": {}},
                ]}},
            "case_outcomes": {"anthropic_skills.agent_suite": [
                ["pdf", "doc", False], ["deck", "doc", False], ["sheet", "doc", True]]},
        })
        self.archive("skillcraft-final", {
            "coverage_ok": True, "expected_tasks": 2, "baseline_tasks": 2, "evolution_tasks": 2,
            "baseline_pass_rate": 50, "evolution_pass_rate": 100,
            "arm_counts": {"baseline": {"graded_tasks": 2, "agent_error_count": False}},
            "case_diagnostics": {
                "baseline": [{"task": "deck", "variant": "", "execution_issue": "timeout", "eval_error": []},
                             {"task": "sheet"}],
                "evolution": "invalid"},
            "case_outcomes": {"skillcraft.baseline_pass": [["deck", "", False], ["sheet", "", True]],
                              "skillcraft.evolution_pass": [["deck", "", True], ["sheet", "", True]]},
        })
        self.archive("tau-final", {"coverage_ok": True, "simulations": 4, "valid_simulations": 4, "avg_reward": .75})
        out = self.root / "out"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(build_report.main(["--results-dir", str(self.root), "--out-dir", str(out)]), 0)
        card = json.loads((out / "scorecard.json").read_text(encoding="utf-8"))
        metrics = build_report.metric_lookup(card)
        self.assertAlmostEqual(metrics["anthropic_skills.agent_pass_rate"]["value"], 100 / 3)
        self.assertEqual(metrics["skillcraft.pass_gain"]["value"], 50)
        self.assertEqual(metrics["tau-retail.avg_reward"]["value"], .75)
        html = (out / "report.html").read_text(encoding="utf-8")
        md = (out / "summary.md").read_text(encoding="utf-8")
        for output in (html, md):
            self.assertIn("missing slide", output)
            self.assertNotIn("unmatched reason", output)
            self.assertIn("执行超时", output)
            self.assertIn("0.750", output)
        self.assertIn("pdf</td><td>未通过</td><td>未记录</td><td>未记录", html)
        self.assertIn("| 基线组 | 未记录 | 2 | 未记录 | 未记录 | 未记录 | 未记录 |", md)
        self.assertIn("| 基线组 | deck | 未通过 | 执行超时 | 未记录 |", md)
        self.assertIn("| 基线组 | sheet | 通过 | 未记录 | 未记录 |", md)
        self.assertIn("| 进化组 | deck | 通过 | 未记录 | 未记录 |", md)

    def test_wrong_diagnostic_container_types_preserve_scores(self):
        self.archive("go-benchmarks-report", {
            "benchmarks": {"anthropic_skills": {"tool_suite": "passed", "agent_execution": "completed",
                                               "agent_suite": "failed", "agent_case_failures": "bad"}},
            "case_outcomes": {"anthropic_skills.agent_suite": [["pdf", "doc", False]]},
        })
        for counts in (None, [], {"baseline": [2], "evolution": 1}):
            with self.subTest(counts=counts):
                self.archive("skillcraft-final", {
                    "coverage_ok": True, "arm_counts": counts, "case_diagnostics": [],
                    "evolution_pass_rate": 0, "case_outcomes": {"skillcraft.evolution_pass": [["slide", "", False]]}})
                card = self.card()
                self.assertEqual(build_report.metric_lookup(card)["skillcraft.evolution_pass"]["value"], 0)
                md = build_report.render_markdown(card)
                self.assertIn("| 文档 | pdf | 未通过 | 未记录 | 未记录 |", md)
                self.assertIn("| 进化组 | slide | 未通过 | 未记录 | 未记录 |", md)

    def test_native_scores_and_failed_case_evidence(self):
        self.archive("summary-qmsum-final", {"cases": 1, "summary": {
            "count": 1, "avg_f1": .25, "avg_rouge_1": .25, "avg_rouge_2": 0, "avg_rouge_l": .19}})
        self.archive("tau-final", {
            "coverage_ok": True, "simulations": 2, "avg_reward": 0, "valid_simulations": 1, "pass_hat_1": 0,
            "case_outcomes": {"tau-retail.pass_hat_1": [["task-a", "trial 0", False], ["task-b", "trial 1", None]]},
            "failure_details": {"tau-retail.pass_hat_1": [
                {"id": "task-a", "variant": "trial 0", "reason": "missing <order>"},
                {"id": "task-b", "variant": "trial 1", "reason": "execution failed"}]}})
        card = self.card()
        sheet = build_report.score_table(card, build_report.bench_lookup(card), build_report.metric_lookup(card), "框架机制")
        self.assertIn("摘要模式 · ROUGE-2</span><span class=\"pair-val\">0.000", sheet)
        self.assertNotIn("空回答率", sheet)
        failures = build_report.failed_case_section(card, build_report.bench_lookup(card)["tau-retail"])
        self.assertIn("missing &lt;order&gt;", failures)
        self.assertNotIn("task-b", failures)

    def test_first_build_and_missing_archive(self):
        self.tools(True)
        current = self.card()
        self.assertEqual(len(current["dimensions"]), 7)
        self.assertTrue(all(d["delta"] is None for d in current["dimensions"]))
        first = build_report.render_html(current)
        self.assertIn("ToolSearch", first)
        self.assertIn("QMSum", first)
        self.assertIn("评测成绩", first)
        self.assertIn("本次没有可用于对比的基线", first)
        self.assertRegex(first, r'class="delta-reading[^"]*"[^>]*>[^<]*75\.0%')
        (self.root / "go-benchmarks-report.zip").unlink()
        missing = self.card(current)
        self.assertIsNone(self.dimension(missing, "tool_use")["delta"])
        self.assertIn("缺失", build_report.render_html(missing))

    def test_different_case_ids_with_same_count_do_not_compare(self):
        self.tools(False)
        previous = self.card()
        previous["case_outcomes"]["anthropic_skills.agent_suite"][0][0] = "retired-case"
        current = self.card(previous)
        dim = self.dimension(current, "tool_use")
        agent = next(b for b in dim["benchmarks"] if b["id"] == "anthropic_skills")
        self.assertIsNone(agent["delta"])
        self.assertIsNone(dim["delta"])
        self.assertEqual(dim["comparable"], 2)

    def test_gaia_timeout_display_keeps_raw_diagnostics(self):
        with zipfile.ZipFile(str(self.root / "gaia.zip"), "w") as archive:
            archive.writestr("gaia/report.json", json.dumps(
                {"total": 16, "accuracy": 93.75, "passed": 15, "timed_out": 1}))
        card = self.card()
        raw = build_report.bench_lookup(card)["gaia"]
        displayed = build_report.bench_lookup(build_report.report_display_card(card))["gaia"]
        self.assertEqual(displayed["status"], "ok")
        self.assertEqual(displayed["issues"], [])
        self.assertEqual(raw["issues"], ["超时 1 题"])
        raw["issues"].append("结果无效：分片 1")
        displayed = build_report.bench_lookup(build_report.report_display_card(card))["gaia"]
        self.assertEqual(displayed["status"], "partial")
        self.assertEqual(displayed["issues"], ["结果无效：分片 1"])

    def test_partial_rag_raw_values_remain_visible(self):
        def knowledge(stem, n, score):
            self.archive(stem, {
                "samples": n, "expected_samples": 100, "coverage_ok": n == 100,
                "metrics": {"faithfulness": score, "answer_correctness": score, "context_recall": score},
            })
        for stem in ("knowledge-final", "knowledge-zh-final"):
            knowledge(stem, 100, .70)
        baseline = self.card()
        knowledge("knowledge-final", 100, .72)
        knowledge("knowledge-zh-final", 75, .90)
        current = self.card(baseline)
        rag = self.dimension(current, "rag")
        self.assertIsNone(rag["delta"])
        scores = {b["id"]: b["delta"] for b in rag["benchmarks"]}
        self.assertAlmostEqual(scores["knowledge-en"], 2.0)
        self.assertIsNone(scores["knowledge-zh"])
        metric = next(m for m in current["metrics"] if m["id"] == "knowledge-zh.faithfulness")
        self.assertEqual((metric["prev"], metric["value"], metric["delta"]), (.70, .90, None))
        rendered = build_report.render_html(current)
        self.assertIn("RGB 中文 · 基线 70.0 · 本次 90.0", rendered)
        overview = self.capability_card(current, "rag")
        self.assertIn("实测分差", overview)
        self.assertIn("+11.00", overview)
        self.assertIn('class="score-values"', rendered)
        summary = build_report.conclusion_section(current)
        self.assertNotIn("RGB 中文", summary)
        detail = rendered.split('<article id="bench-knowledge-zh"', 1)[1].split("</article>", 1)[0]
        self.assertIn('<td class="up">+0.200</td>', detail)
        self.assertNotIn("覆盖不同", rendered)
        self.assertNotIn("覆盖不同", build_report.render_markdown(current))
        self.assertEqual(metric["comparison_reason"], "覆盖不同")


if __name__ == "__main__":
    unittest.main()
