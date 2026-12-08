//
// Tencent is pleased to support the open source community by making
// trpc-agent-go available.
//
// Copyright (C) 2025 Tencent.  All rights reserved.
//
// trpc-agent-go is licensed under the Apache License Version 2.0.
//
//

package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"time"

	"trpc.group/trpc-go/trpc-agent-go/agent"
	"trpc.group/trpc-go/trpc-agent-go/agent/llmagent"
	"trpc.group/trpc-go/trpc-agent-go/codeexecutor"
	"trpc.group/trpc-go/trpc-agent-go/event"
	"trpc.group/trpc-go/trpc-agent-go/model"
	"trpc.group/trpc-go/trpc-agent-go/model/openai"
	"trpc.group/trpc-go/trpc-agent-go/planner/react"
	"trpc.group/trpc-go/trpc-agent-go/runner"
	"trpc.group/trpc-go/trpc-agent-go/session"
	"trpc.group/trpc-go/trpc-agent-go/session/inmemory"
	skillrepo "trpc.group/trpc-go/trpc-agent-go/skill"
)

const (
	agentSessionPrefix = benchAgentName + "-"
)

type docCaseAnswer struct {
	Skill        string `json:"skill"`
	FirstHeading string `json:"first_heading"`
}

type toolCall struct {
	ID   string
	Name string
	Args []byte
}

type toolResult struct {
	ToolID  string
	Name    string
	Content string
}

type runCapture struct {
	workspace   *runWorkspace
	ToolCalls   []toolCall
	ToolResults []toolResult
	AnswerText  string
	Usage       usageTotals
}

type usageTotals struct {
	Steps             int
	PromptTokens      int
	CachedTokens      int
	CacheCreateTokens int
	CacheReadTokens   int
	CompletionTokens  int
	TotalTokens       int
}

type agentToolChoiceStats struct {
	Benchmark     string            `json:"benchmark"`
	Model         string            `json:"model"`
	SkillRun      int               `json:"skill_run"`
	WorkspaceExec int               `json:"workspace_exec"`
	Other         int               `json:"other"`
	Cases         map[string]string `json:"cases"`

	path string
}

func newAgentToolChoiceStats(
	path string,
	modelName string,
) *agentToolChoiceStats {
	s := &agentToolChoiceStats{
		Benchmark: "anthropic_skills_agent",
		Model:     modelName,
		Cases:     map[string]string{},
		path:      path,
	}
	s.flush()
	return s
}

func (s *agentToolChoiceStats) record(skillName, toolName string) {
	if s == nil {
		return
	}
	switch toolName {
	case toolSkillRun:
		s.SkillRun++
	case toolWorkspaceExec:
		s.WorkspaceExec++
	default:
		s.Other++
	}
	if s.Cases == nil {
		s.Cases = map[string]string{}
	}
	s.Cases[skillName] = toolName
	s.flush()
}

func (s *agentToolChoiceStats) flush() {
	if s == nil || strings.TrimSpace(s.path) == "" {
		return
	}
	data, err := json.MarshalIndent(s, "", "  ")
	if err != nil {
		return
	}
	data = append(data, '\n')
	// The metric is informational; failing to write it must not fail
	// the suite.
	_ = os.WriteFile(s.path, data, 0o644)
}

func checkAgentEnv(modelName string) error {
	if strings.TrimSpace(modelName) == "" {
		return fmt.Errorf("empty model name")
	}
	if strings.TrimSpace(os.Getenv("OPENAI_API_KEY")) == "" {
		return fmt.Errorf("OPENAI_API_KEY is not set")
	}
	return nil
}

func runAgentSuite(
	repo skillrepo.Repository,
	exec codeexecutor.CodeExecutor,
	workRoot string,
	modelName string,
	skipDocCases bool,
	withExec bool,
	onlySkill string,
	debug bool,
	progress bool,
) error {
	agt := newBenchAgent(
		repo,
		exec,
		modelName,
		llmagent.SkillLoadModeTurn,
		false,
	)
	r := runner.NewRunner(defaultAppName, agt)
	defer r.Close()

	stats := newAgentToolChoiceStats(
		filepath.Join(workRoot, "agent-tool-choice.json"),
		modelName,
	)
	defer func() {
		progressf(
			progress,
			"  🧭 tool_choice: skill_run=%d workspace_exec=%d other=%d",
			stats.SkillRun,
			stats.WorkspaceExec,
			stats.Other,
		)
	}()

	summaries := repo.Summaries()
	sort.Slice(summaries, func(i, j int) bool {
		return summaries[i].Name < summaries[j].Name
	})

	selected := make([]skillrepo.Summary, 0, len(summaries))
	for _, s := range summaries {
		if onlySkill == "" || s.Name == onlySkill {
			selected = append(selected, s)
		}
	}

	progressf(progress, "🤖 Agent Suite")
	progressf(progress, "  Model: %s", modelName)
	progressf(progress, "  Skills: %d", len(selected))
	if len(selected) == 0 {
		return fmt.Errorf("no skills selected for agent evaluation")
	}
	var cases []agentCase
	if !skipDocCases {
		for _, s := range selected {
			name := s.Name
			cases = append(cases, agentCase{"doc", name, func() error {
				return runAgentDocCase(r, repo, name, stats, debug, progress)
			}})
		}
	}
	if withExec && !skipDocCases {
		cases = append(cases, agentCase{"extra", skillInternalComms, func() error {
			return runInternalCommsSelectDocsCase(r, repo, debug, progress)
		}})
	}
	if withExec && onlySkill == "" {
		cases = append(cases,
			agentCase{"composed", scenarioBrandLanding, func() error {
				return runScenarioBrandLanding(r, repo, debug, progress)
			}},
			agentCase{"composed", scenarioLaunchKit, func() error {
				return runScenarioLaunchKit(r, repo, debug, progress)
			}},
			agentCase{"composed", scenarioDocxToPPTX, func() error {
				return runScenarioDocxToPPTX(r, debug, progress)
			}},
			agentCase{"composed", scenarioTemplateToValidate, func() error {
				return runScenarioTemplateToValidate(r, debug, progress)
			}},
		)
	}
	return runAgentCases(cases, workRoot, progress)
}

const (
	stateValueLoaded  = "1"
	stateValueAllDocs = "*"
)

func runTokenReportSuite(
	repo skillrepo.Repository,
	exec codeexecutor.CodeExecutor,
	modelName string,
	allDocs bool,
	debug bool,
	progress bool,
) error {
	agt := newBenchAgent(
		repo,
		exec,
		modelName,
		llmagent.SkillLoadModeSession,
		false,
	)
	svc := inmemory.NewSessionService()
	r := runner.NewRunner(
		defaultAppName,
		agt,
		runner.WithSessionService(svc),
	)
	defer r.Close()

	progressf(progress, "📊 Token Report Suite")
	progressf(progress, "  Model: %s", modelName)
	progressf(progress, "  Scenario: %s", scenarioBrandLanding)
	progressf(progress, "  Full injection docs: %t", allDocs)

	progressf(progress, "  Mode A: progressive disclosure")
	progressiveSession := agentSessionPrefix + "token-a-" +
		scenarioBrandLanding
	a, err := runBrandLandingForTokenReport(
		r,
		repo,
		progressiveSession,
		debug,
		progress,
	)
	if err != nil {
		return fmt.Errorf("progressive: %w", err)
	}

	progressf(progress, "  Mode B: full injection (all skills)")
	fullSession := agentSessionPrefix + "token-b-" +
		scenarioBrandLanding
	if err := createAllSkillsSession(
		svc,
		fullSession,
		repo,
		allDocs,
	); err != nil {
		return fmt.Errorf("full injection: %w", err)
	}
	b, err := runBrandLandingForTokenReport(
		r,
		repo,
		fullSession,
		debug,
		progress,
	)
	if err != nil {
		return fmt.Errorf("full injection: %w", err)
	}

	printTokenComparison(a.Usage, b.Usage, progress)
	return nil
}

func createAllSkillsSession(
	svc session.Service,
	sessionID string,
	repo skillrepo.Repository,
	allDocs bool,
) error {
	if svc == nil {
		return fmt.Errorf("nil session service")
	}
	if repo == nil {
		return fmt.Errorf("nil repo")
	}
	state := make(session.StateMap)
	for _, s := range repo.Summaries() {
		state[skillrepo.LoadedKey(benchAgentName, s.Name)] = []byte(
			stateValueLoaded,
		)
		if allDocs {
			state[skillrepo.DocsKey(benchAgentName, s.Name)] = []byte(
				stateValueAllDocs,
			)
		}
	}
	key := session.Key{
		AppName:   defaultAppName,
		UserID:    defaultUserID,
		SessionID: sessionID,
	}
	_, err := svc.CreateSession(context.Background(), key, state)
	return err
}

func printTokenComparison(a usageTotals, b usageTotals, progress bool) {
	progressf(progress, "  📊 Token Summary (sum across model calls)")
	progressf(
		progress,
		"    A prompt=%d completion=%d total=%d steps=%d",
		a.PromptTokens,
		a.CompletionTokens,
		a.TotalTokens,
		a.Steps,
	)
	progressf(
		progress,
		"    B prompt=%d completion=%d total=%d steps=%d",
		b.PromptTokens,
		b.CompletionTokens,
		b.TotalTokens,
		b.Steps,
	)

	if b.TotalTokens <= 0 || b.PromptTokens <= 0 {
		return
	}
	totalSavings := 100.0 * (1.0 -
		float64(a.TotalTokens)/float64(b.TotalTokens))
	promptSavings := 100.0 * (1.0 -
		float64(a.PromptTokens)/float64(b.PromptTokens))
	progressf(
		progress,
		"    Savings: total=%.2f%% prompt=%.2f%%",
		totalSavings,
		promptSavings,
	)
}

func newBenchAgent(
	repo skillrepo.Repository,
	exec codeexecutor.CodeExecutor,
	modelName string,
	skillLoadMode string,
	loadedInToolResults bool,
) agent.Agent {
	m := openai.New(modelName)

	maxTokens := intPtr(4096)
	stream := false
	gen := model.GenerationConfig{
		MaxTokens: maxTokens,
		Stream:    stream,
	}
	if strings.Contains(strings.ToLower(modelName), "gpt-5") {
		maxTokens = intPtr(8192)
		gen.MaxTokens = maxTokens
		reasoning := "low"
		gen.ReasoningEffort = &reasoning
	} else {
		gen.Temperature = floatPtr(0.0)
	}

	opts := []llmagent.Option{
		llmagent.WithModel(m),
		llmagent.WithSkills(repo),
		llmagent.WithSkillLoadMode(skillLoadMode),
		llmagent.WithCodeExecutor(exec),
		llmagent.WithPlanner(react.New()),
		llmagent.WithMaxToolIterations(20),
		llmagent.WithGenerationConfig(gen),
		llmagent.WithInstruction(benchSystemPrompt()),
	}
	if loadedInToolResults {
		opts = append(
			opts,
			llmagent.WithSkillsLoadedContentInToolResults(true),
		)
	}
	return llmagent.New(
		benchAgentName,
		opts...,
	)
}

func benchSystemPrompt() string {
	return strings.Join([]string{
		"You are running a benchmark.",
		"You MUST follow user instructions exactly.",
		"Required tool calls are mandatory.",
		"JSON-only rules apply to the final assistant message only.",
	}, "\n")
}

type agentCase struct {
	group, name string
	run         func() error
}

type agentCaseResult struct {
	Group       string `json:"group"`
	Name        string `json:"name"`
	Passed      *bool  `json:"passed"`
	FailureType string `json:"failure_type,omitempty"`
	Reason      string `json:"reason,omitempty"`
}

// Only assertion failures are eligible for report-only mode. Any error from
// the runner, fixtures or result writer must still fail the evaluation.
type suiteQualityFailure struct{ error }

func (e *suiteQualityFailure) Unwrap() error { return e.error }

func runAgentCases(cases []agentCase, workRoot string, progress bool) error {
	if len(cases) == 0 {
		return fmt.Errorf("no agent cases selected")
	}
	results := make([]agentCaseResult, 0, len(cases))
	var mismatches, executionErrors []error
	for i, c := range cases {
		progressf(progress, "Agent case [%d/%d]: %s/%s", i+1, len(cases), c.group, c.name)
		err := c.run()
		passed := err == nil
		result := agentCaseResult{Group: c.group, Name: c.name, Passed: &passed}
		if err != nil {
			failure := fmt.Errorf("%s/%s: %w", c.group, c.name, err)
			result.Reason = shortFailureReason(err)
			var mismatch *caseMismatch
			if errors.As(err, &mismatch) {
				result.FailureType = "assertion_failure"
				mismatches = append(mismatches, failure)
			} else {
				result.FailureType = "execution_error"
				result.Passed = nil
				executionErrors = append(executionErrors, failure)
			}
			progressf(progress, "  %v", failure)
		}
		results = append(results, result)
	}
	progressf(progress, "Agent suite: %d passed, %d failed, %d execution errors, %d total",
		len(results)-len(mismatches)-len(executionErrors), len(mismatches), len(executionErrors), len(results))
	for _, result := range results {
		status := "ERROR"
		if result.Passed != nil {
			status = "FAIL"
			if *result.Passed {
				status = "PASS"
			}
		}
		progressf(progress, "  %s %s/%s", status, result.Group, result.Name)
	}
	if err := writeAgentCaseResults(workRoot, results); err != nil {
		executionErrors = append(executionErrors, fmt.Errorf("write agent case results: %w", err))
	}
	if len(executionErrors) > 0 {
		return errors.Join(executionErrors...)
	}
	if len(mismatches) > 0 {
		return &suiteQualityFailure{errors.Join(mismatches...)}
	}
	return nil
}

// Header dumps can contain quoted values, lists, and multi-part credentials.
// Drop the rest of the line once a credential header starts.
var credentialHeader = regexp.MustCompile(`(?i)\b(?:proxy-authorization|authorization|(?:[a-z0-9]+[-_])*(?:api[-_]key|routing[-_]key|auth[-_]token))(?:\\?["'])?[ \t]*[:=]`)

func shortFailureReason(err error) string {
	message := err.Error()
	var secrets []string
	for _, name := range []string{
		"OPENAI_API_KEY", "MODEL_GATEWAY_ROUTING_KEY", "SMG_ROUTING_KEY",
		"OPENAI_EMBEDDING_API_KEY", "EMBEDDING_API_KEY", "EMBEDDING_SMG_ROUTING_KEY",
		"EVAL_API_KEY", "ANTHROPIC_API_KEY",
	} {
		if secret := os.Getenv(name); secret != "" {
			secrets = append(secrets, secret)
		}
	}
	// A gateway key may share a prefix with another configured key.
	sort.Slice(secrets, func(i, j int) bool { return len(secrets[i]) > len(secrets[j]) })
	for _, secret := range secrets {
		message = strings.ReplaceAll(message, secret, "[redacted]")
	}
	line, _, _ := strings.Cut(message, "\n")
	line, _, _ = strings.Cut(line, " tool_calls=")
	line, _, _ = strings.Cut(line, " answer=")
	if header := credentialHeader.FindStringIndex(line); header != nil {
		line = line[:header[1]] + " [redacted]"
	}
	chars := []rune(strings.TrimSpace(line))
	if len(chars) > 240 {
		return string(chars[:239]) + "…"
	}
	return string(chars)
}

func writeAgentCaseResults(workRoot string, results []agentCaseResult) error {
	if err := os.MkdirAll(workRoot, 0o755); err != nil {
		return err
	}
	data, err := json.MarshalIndent(results, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(filepath.Join(workRoot, "agent-cases.json"), data, 0o644)
}

func runAgentDocCase(
	r runner.Runner,
	repo skillrepo.Repository,
	skillName string,
	stats *agentToolChoiceStats,
	debug bool,
	progress bool,
) error {
	wantHeading, wantDocs, err := expectedSkillBasics(repo, skillName)
	if err != nil {
		return err
	}
	msg := model.NewUserMessage(docCasePrompt(skillName))

	sessionID := agentSessionPrefix + skillName
	cap, err := runOnce(r, defaultUserID, sessionID, msg, debug, progress)
	if err != nil {
		return err
	}
	if !hasSkillToolCall(cap.ToolCalls, toolSkillLoad, skillName) {
		return mismatchf("%s: missing skill_load%s",
			skillName, debugSuffix(cap, debug))
	}
	if !hasSkillToolCall(cap.ToolCalls, toolSkillListDocs, skillName) {
		return mismatchf("%s: missing skill_list_docs%s",
			skillName, debugSuffix(cap, debug))
	}
	if err := requireSuccessfulSkillRun(cap, skillName, debug); err != nil {
		return err
	}
	toolName := skillExecTool(cap.ToolCalls, skillName)
	stats.record(skillName, toolName)
	progressf(progress, "  🧭 %s tool_choice=%s", skillName, toolName)
	gotDocs := listDocsCount(cap.ToolResults)
	if gotDocs != wantDocs {
		return mismatchf("%s: doc_count=%d, want %d",
			skillName, gotDocs, wantDocs)
	}
	gotHeading, ok := headingFromLastSkillRun(cap.ToolResults)
	if !ok {
		return mismatchf("%s: missing skill_run stdout%s",
			skillName, debugSuffix(cap, debug))
	}
	if gotHeading != wantHeading {
		return mismatchf("%s: heading mismatch%s",
			skillName, debugSuffix(cap, debug))
	}
	return nil
}

func expectedSkillBasics(
	repo skillrepo.Repository,
	skillName string,
) (string, int, error) {
	if repo == nil {
		return "", 0, fmt.Errorf("nil repo")
	}
	sk, err := repo.Get(skillName)
	if err != nil || sk == nil {
		return "", 0, fmt.Errorf("skill %q not found", skillName)
	}
	root, err := repo.Path(skillName)
	if err != nil {
		return "", 0, err
	}
	body, err := os.ReadFile(filepath.Join(root, skillDefinitionFile))
	if err != nil {
		return "", 0, err
	}
	return firstHeading(string(body)), len(sk.Docs), nil
}

func firstHeading(body string) string {
	body = strings.ReplaceAll(body, "\r\n", "\n")
	for _, line := range strings.Split(body, "\n") {
		trimmed := strings.TrimLeft(line, " \t")
		if strings.HasPrefix(trimmed, "#") {
			return strings.TrimSpace(line)
		}
	}
	return ""
}

func docCasePrompt(skillName string) string {
	lines := []string{
		"Do this exactly:",
		"1) Call skill_load for skill " + jsonQuote(skillName),
		"2) Call skill_list_docs for the same skill",
		"3) Call skill_run to find the first heading line in " +
			skillDefinitionFile,
		"   (first line whose trimmed line starts with '#')",
		"4) Return ONLY JSON:",
		`{"skill":` + jsonQuote(skillName) + `,"ok":true}`,
		"",
		"For skill_run, run a simple shell pipeline such as:",
		`grep -E '^[[:space:]]*#' ` + skillDefinitionFile +
			` | head -n 1`,
	}
	return strings.Join(lines, "\n")
}

func runInternalCommsSelectDocsCase(
	r runner.Runner,
	repo skillrepo.Repository,
	debug bool,
	progress bool,
) error {
	wantLines, err := expected3PFormatLines(repo)
	if err != nil {
		return err
	}
	msg := model.NewUserMessage(internalCommsPrompt())
	sessionID := agentSessionPrefix + skillInternalComms + "-docs"
	start := time.Now()
	cap, err := runOnce(r, defaultUserID, sessionID, msg, debug, progress)
	if err != nil {
		return err
	}
	progressf(
		progress,
		"  ✅ internal-comms done in %s",
		time.Since(start).Truncate(time.Millisecond),
	)
	if !hasSkillToolCall(cap.ToolCalls, toolSkillLoad,
		skillInternalComms) {
		return mismatchf("internal-comms: missing skill_load%s",
			debugSuffix(cap, debug))
	}
	if !hasSelectDocsCall(cap.ToolCalls, skillInternalComms,
		"examples/3p-updates.md") {
		return mismatchf("internal-comms: missing skill_select_docs%s",
			debugSuffix(cap, debug))
	}
	if err := requireSuccessfulSkillRun(cap, skillInternalComms, debug); err != nil {
		return err
	}
	gotLines, ok := formatLinesFromLastSkillRun(cap.ToolResults)
	if !ok {
		return mismatchf("internal-comms: missing skill_run stdout%s",
			debugSuffix(cap, debug))
	}
	if len(gotLines) != len(wantLines) {
		return mismatchf("internal-comms: wrong line count%s",
			debugSuffix(cap, debug))
	}
	for i := range wantLines {
		if strings.TrimSpace(gotLines[i]) != wantLines[i] {
			return mismatchf("internal-comms: line %d mismatch%s",
				i, debugSuffix(cap, debug))
		}
	}
	return nil
}

func debugSuffix(cap runCapture, debug bool) string {
	if !debug {
		return ""
	}
	return fmt.Sprintf(" tool_calls=%s answer=%q",
		strings.Join(toolCallNames(cap.ToolCalls), ","),
		strings.TrimSpace(cap.AnswerText),
	)
}

func toolCallNames(calls []toolCall) []string {
	out := make([]string, 0, len(calls))
	for _, c := range calls {
		out = append(out, c.Name)
	}
	return out
}

func requireSkillLoad(
	cap runCapture,
	skillName string,
	debug bool,
) error {
	if hasSkillToolCall(cap.ToolCalls, toolSkillLoad, skillName) {
		return nil
	}
	return fmt.Errorf("missing skill_load %q%s",
		skillName, debugSuffix(cap, debug))
}

func requireSuccessfulSkillRun(
	cap runCapture,
	skillName string,
	debug bool,
) error {
	var (
		found bool
		last  error
	)
	for _, c := range cap.ToolCalls {
		if !isSkillExecCall(c, skillName) {
			continue
		}
		found = true
		res, ok := toolResultForCall(
			cap.ToolResults,
			runToolCall{ID: c.ID},
		)
		if !ok {
			last = fmt.Errorf("missing tool result for skill execution %q",
				skillName)
			continue
		}
		_, exitCode, timedOut, ok := skillExecOutput(res.Name, res.Content)
		if !ok {
			last = fmt.Errorf("invalid skill execution result for %q",
				skillName)
			continue
		}
		if exitCode == 0 && !timedOut {
			return nil
		}
		if timedOut {
			last = fmt.Errorf("skill execution timed out for %q", skillName)
			continue
		}
		last = mismatchf("skill execution failed for %q: exit=%d timeout=%t",
			skillName, exitCode, timedOut)
	}
	if !found {
		return mismatchf("missing skill execution %q%s",
			skillName, debugSuffix(cap, debug))
	}
	if last != nil {
		if debug {
			return fmt.Errorf("%w%s", last, debugSuffix(cap, debug))
		}
		return last
	}
	return fmt.Errorf("missing skill execution result %q%s",
		skillName, debugSuffix(cap, debug))
}

func headingFromLastSkillRun(results []toolResult) (string, bool) {
	for i := len(results) - 1; i >= 0; i-- {
		stdout, _, _, ok := skillExecOutput(
			results[i].Name,
			results[i].Content,
		)
		if !ok {
			continue
		}
		h := headingFromStdout(stdout)
		if h != "" {
			return h, true
		}
	}
	return "", false
}

func headingFromStdout(stdout string) string {
	for _, line := range strings.Split(stdout, "\n") {
		s := strings.TrimSpace(line)
		if s == "" {
			continue
		}
		i := strings.IndexByte(s, '#')
		if i < 0 {
			continue
		}
		return strings.TrimSpace(s[i:])
	}
	return ""
}

func formatLinesFromLastSkillRun(results []toolResult) ([]string, bool) {
	for i := len(results) - 1; i >= 0; i-- {
		stdout, _, _, ok := skillExecOutput(
			results[i].Name,
			results[i].Content,
		)
		if !ok {
			continue
		}
		var out []string
		for _, line := range strings.Split(stdout, "\n") {
			s := strings.TrimSpace(line)
			if s == "" {
				continue
			}
			out = append(out, s)
		}
		if len(out) >= 4 {
			return out[:4], true
		}
		return out, len(out) > 0
	}
	return nil, false
}

func internalCommsPrompt() string {
	doc := "examples/3p-updates.md"
	awkCmd := "awk '/\\\\[pick an emoji\\\\]/{print; " +
		"getline; print; getline; print; getline; print; exit}' " +
		doc
	lines := []string{
		"Use the internal-comms skill.",
		"1) Call skill_load for " + jsonQuote(skillInternalComms),
		"2) Call skill_select_docs with mode=replace and docs=" +
			"[" + jsonQuote(doc) + "]",
		"3) Call skill_run to print the 4-line Formatting template:",
		awkCmd,
		"4) Return ONLY JSON: " +
			`{"skill":` + jsonQuote(skillInternalComms) +
			`,"ok":true}`,
	}
	return strings.Join(lines, "\n")
}

func expected3PFormatLines(repo skillrepo.Repository) ([]string, error) {
	if repo == nil {
		return nil, fmt.Errorf("nil repo")
	}
	sk, err := repo.Get(skillInternalComms)
	if err != nil || sk == nil {
		return nil, fmt.Errorf("internal-comms not found")
	}
	var doc string
	for _, d := range sk.Docs {
		if d.Path == "examples/3p-updates.md" {
			doc = d.Content
			break
		}
	}
	if strings.TrimSpace(doc) == "" {
		return nil, fmt.Errorf("missing examples/3p-updates.md")
	}
	lines := strings.Split(strings.ReplaceAll(doc, "\r\n", "\n"), "\n")
	for i := 0; i < len(lines); i++ {
		if strings.Contains(lines[i], "[pick an emoji]") {
			if i+3 < len(lines) {
				out := []string{
					strings.TrimSpace(lines[i]),
					strings.TrimSpace(lines[i+1]),
					strings.TrimSpace(lines[i+2]),
					strings.TrimSpace(lines[i+3]),
				}
				return out, nil
			}
			break
		}
	}
	return nil, fmt.Errorf("format template not found")
}

func runOnce(
	r runner.Runner,
	userID string,
	sessionID string,
	msg model.Message,
	debug bool,
	progress bool,
) (runCapture, error) {
	ws := &runWorkspace{}
	ctx := context.WithValue(context.Background(), workspaceCaptureKey{}, ws)
	events, err := r.Run(ctx, userID, sessionID, msg)
	if err != nil {
		return runCapture{}, err
	}
	pr := newAgentPrinter(progress, debug)
	capture, err := collect(events, pr)
	capture.workspace = ws
	return capture, err
}

type agentPrinter struct {
	enabled bool
	debug   bool

	step  int
	tools int

	toolIDToName map[string]string
}

func newAgentPrinter(enabled bool, debug bool) *agentPrinter {
	return &agentPrinter{
		enabled:      enabled,
		debug:        debug,
		toolIDToName: make(map[string]string),
	}
}

func (p *agentPrinter) event(ev *event.Event) {
	if !p.enabled || ev == nil {
		return
	}
	if ev.Error != nil {
		progressf(p.enabled, "  event error: %s",
			strings.TrimSpace(ev.Error.Message))
	}
	if ev.Response == nil {
		return
	}
	if p.debug && ev.Response.Object != "" {
		progressf(p.enabled, "  event object: %s", ev.Response.Object)
	}
	if ev.Response.Usage != nil {
		p.step++
		p.printUsage(*ev.Response.Usage)
	}
	for _, ch := range ev.Response.Choices {
		p.message(ch.Message)
		p.message(ch.Delta)
	}
}

func (p *agentPrinter) printUsage(u model.Usage) {
	progressf(
		p.enabled,
		"  📊 Step %d | Tokens: %d (in:%d out:%d)",
		p.step,
		u.TotalTokens,
		u.PromptTokens,
		u.CompletionTokens,
	)
}

func (p *agentPrinter) message(m model.Message) {
	if !p.enabled {
		return
	}
	if len(m.ToolCalls) > 0 {
		p.toolCalls(m.ToolCalls)
		return
	}
	if m.Role == model.RoleTool && strings.TrimSpace(m.Content) != "" {
		p.toolResult(m)
		return
	}
	if m.Role == model.RoleAssistant &&
		strings.TrimSpace(m.Content) != "" &&
		len(m.ToolCalls) == 0 {
		p.assistantText(m.Content)
		return
	}
	if p.debug && strings.TrimSpace(m.Content) != "" {
		progressf(p.enabled, "  %s:", m.Role)
		p.printBlock("    ", m.Content, defaultPreviewChars)
	}
}

func (p *agentPrinter) toolCalls(calls []model.ToolCall) {
	progressf(p.enabled, "  🔧 Tool Calls: %d", len(calls))
	p.tools += len(calls)
	for i, c := range calls {
		name := c.Function.Name
		progressf(p.enabled, "    [%d] %s", i+1, name)
		if c.ID != "" {
			p.toolIDToName[c.ID] = name
		}

		argText := strings.TrimSpace(string(c.Function.Arguments))
		if argText == "" {
			continue
		}
		progressf(p.enabled, "        Args:")
		p.printBlock("          ", argText, defaultPreviewChars)
		if p.debug && c.ID != "" {
			progressf(p.enabled, "      tool_id: %s", c.ID)
		}
	}
}

func (p *agentPrinter) toolResult(m model.Message) {
	name := m.ToolName
	if name == "" && m.ToolID != "" {
		name = p.toolIDToName[m.ToolID]
	}
	if name == "" {
		name = "unknown"
	}
	progressf(p.enabled, "  ✅ Tool Result [%s]:", name)
	p.printBlock("    ", m.Content, defaultPreviewChars)
	if p.debug && m.ToolID != "" {
		progressf(p.enabled, "    tool_id: %s", m.ToolID)
	}
}

func (p *agentPrinter) assistantText(content string) {
	progressf(p.enabled, "  💭 Agent Response:")
	p.printBlock("    ", content, defaultPreviewChars)
}

func (p *agentPrinter) printBlock(
	prefix string,
	content string,
	maxChars int,
) {
	printTextBlock(
		p.enabled,
		p.debug,
		prefix,
		content,
		maxChars,
	)
}

func collect(
	events <-chan *event.Event,
	pr *agentPrinter,
) (runCapture, error) {
	var out runCapture
	var runErr error
	var sawChoice bool
	seenUsage := make(map[string]struct{})
	for ev := range events {
		if ev == nil || ev.Response == nil {
			if ev != nil {
				pr.event(ev)
			}
			continue
		}
		pr.event(ev)
		if ev.Error != nil && runErr == nil {
			runErr = fmt.Errorf("%s: %s",
				ev.Error.Type,
				strings.TrimSpace(ev.Error.Message),
			)
		}
		accumulateUsage(&out.Usage, ev.Response, seenUsage)
		for _, ch := range ev.Choices {
			sawChoice = true
			out = mergeChoice(out, ch.Message)
			out = mergeChoice(out, ch.Delta)
		}
	}
	out.AnswerText = strings.TrimSpace(out.AnswerText)
	if pr != nil && pr.enabled {
		progressf(
			pr.enabled,
			"  ✅ Final response | Steps: %d, Tool calls: %d",
			pr.step,
			pr.tools,
		)
	}
	if runErr != nil {
		return out, runErr
	}
	if !sawChoice {
		return out, fmt.Errorf("model stream ended without choices")
	}
	return out, nil
}

func accumulateUsage(
	totals *usageTotals,
	resp *model.Response,
	seen map[string]struct{},
) {
	if totals == nil || resp == nil || resp.Usage == nil {
		return
	}
	id := strings.TrimSpace(resp.ID)
	if id != "" {
		if _, ok := seen[id]; ok {
			return
		}
		seen[id] = struct{}{}
	}
	totals.Steps++
	totals.PromptTokens += resp.Usage.PromptTokens
	totals.CachedTokens += resp.Usage.PromptTokensDetails.CachedTokens
	totals.CacheCreateTokens +=
		resp.Usage.PromptTokensDetails.CacheCreationTokens
	totals.CacheReadTokens += resp.Usage.PromptTokensDetails.CacheReadTokens
	totals.CompletionTokens += resp.Usage.CompletionTokens
	totals.TotalTokens += resp.Usage.TotalTokens
}

func mergeChoice(out runCapture, m model.Message) runCapture {
	if m.Content != "" && m.Role == model.RoleAssistant {
		out.AnswerText = m.Content
	}
	for _, tc := range m.ToolCalls {
		out.ToolCalls = append(out.ToolCalls, toolCall{
			ID:   tc.ID,
			Name: tc.Function.Name,
			Args: tc.Function.Arguments,
		})
	}
	if m.ToolName != "" && m.Content != "" {
		out.ToolResults = append(out.ToolResults, toolResult{
			ToolID:  m.ToolID,
			Name:    m.ToolName,
			Content: m.Content,
		})
	}
	return out
}

func hasSkillToolCall(
	calls []toolCall,
	toolName string,
	skillName string,
) bool {
	for _, c := range calls {
		if c.Name != toolName {
			continue
		}
		var in struct {
			Skill string `json:"skill"`
		}
		if err := json.Unmarshal(c.Args, &in); err != nil {
			continue
		}
		if in.Skill == skillName {
			return true
		}
	}
	return false
}

func hasSkillExecCall(calls []toolCall, skillName string) bool {
	for _, c := range calls {
		if isSkillExecCall(c, skillName) {
			return true
		}
	}
	return false
}

func isSkillExecCall(c toolCall, skillName string) bool {
	switch c.Name {
	case toolSkillRun:
		var in skillRunArgs
		return json.Unmarshal(c.Args, &in) == nil && in.Skill == skillName
	case toolWorkspaceExec:
		var in workspaceExecArgs
		if json.Unmarshal(c.Args, &in) != nil {
			return false
		}
		if skillCwdMatches(in.Cwd, skillName) {
			return true
		}
		return commandReferencesSkill(in.Command, skillName)
	}
	return false
}

func skillExecTool(calls []toolCall, skillName string) string {
	for _, c := range calls {
		if c.Name == toolSkillRun && isSkillExecCall(c, skillName) {
			return toolSkillRun
		}
	}
	for _, c := range calls {
		if c.Name == toolWorkspaceExec && isSkillExecCall(c, skillName) {
			return toolWorkspaceExec
		}
	}
	return "other"
}

func commandReferencesSkill(command string, skillName string) bool {
	want := path.Join("skills", skillName)
	rest := strings.TrimSpace(command)
	for {
		idx := strings.Index(rest, want)
		if idx < 0 {
			return false
		}
		rest = rest[idx+len(want):]
		if rest == "" {
			return true
		}
		switch rest[0] {
		case '/', '\\', ' ', '\t', '\n', '\'', '"',
			';', '&', '|', ')', '>', '<':
			return true
		}
	}
}

func skillCwdMatches(cwd string, skillName string) bool {
	cwd = path.Clean(strings.TrimSpace(cwd))
	want := path.Join("skills", skillName)
	return cwd == want || strings.HasSuffix(cwd, "/"+want)
}

func skillExecOutput(
	name string,
	content string,
) (string, int, bool, bool) {
	switch name {
	case toolSkillRun:
		var rr skillRunResult
		if err := json.Unmarshal([]byte(content), &rr); err != nil {
			return "", 0, false, false
		}
		return rr.Stdout, rr.ExitCode, rr.TimedOut, true
	case toolWorkspaceExec:
		var rr workspaceExecResult
		if err := json.Unmarshal([]byte(content), &rr); err != nil {
			return "", 0, false, false
		}
		timedOut := rr.Status == "timed_out" || rr.Status == "timeout"
		return rr.Output, rr.ExitCode, timedOut, true
	}
	return "", 0, false, false
}

func hasSelectDocsCall(
	calls []toolCall,
	skillName string,
	docName string,
) bool {
	for _, c := range calls {
		if c.Name != toolSkillSelectDoc {
			continue
		}
		var in struct {
			Skill string   `json:"skill"`
			Docs  []string `json:"docs"`
			Mode  string   `json:"mode"`
		}
		if err := json.Unmarshal(c.Args, &in); err != nil {
			continue
		}
		if in.Skill != skillName || in.Mode != "replace" {
			continue
		}
		if len(in.Docs) == 1 && in.Docs[0] == docName {
			return true
		}
	}
	return false
}

type runToolCall struct {
	ID      string
	Command string
}

func runScenarioBrandLanding(
	r runner.Runner,
	repo skillrepo.Repository,
	debug bool,
	progress bool,
) error {
	sessionID := agentSessionPrefix + "scenario-" + scenarioBrandLanding
	msg := model.NewUserMessage(brandLandingPrompt())
	cap, err := runOnce(r, defaultUserID, sessionID, msg, debug, progress)
	if err != nil {
		return err
	}
	if err := requireSuccessfulSkillRun(
		cap,
		skillBrandGuide,
		debug,
	); err != nil {
		return fmt.Errorf("scenario brand-landing: %w", err)
	}
	if err := requireSuccessfulSkillRun(
		cap,
		skillFrontendDesign,
		debug,
	); err != nil {
		return fmt.Errorf("scenario brand-landing: %w", err)
	}
	wsDir, err := cap.workspace.directory()
	if err != nil {
		return fmt.Errorf("scenario brand-landing: %w", err)
	}
	if err := verifyBrandLandingOutputs(repo, wsDir); err != nil {
		return fmt.Errorf("scenario brand-landing: %w", err)
	}
	return nil
}

func runBrandLandingForTokenReport(
	r runner.Runner,
	repo skillrepo.Repository,
	sessionID string,
	debug bool,
	progress bool,
) (runCapture, error) {
	msg := model.NewUserMessage(brandLandingPrompt())
	cap, err := runOnce(r, defaultUserID, sessionID, msg, debug, progress)
	if err != nil {
		return cap, err
	}
	if err := requireSuccessfulSkillRun(
		cap,
		skillBrandGuide,
		debug,
	); err != nil {
		return cap, err
	}
	if err := requireSuccessfulSkillRun(
		cap,
		skillFrontendDesign,
		debug,
	); err != nil {
		return cap, err
	}
	wsDir, err := cap.workspace.directory()
	if err != nil {
		return cap, err
	}
	if err := verifyBrandLandingOutputs(repo, wsDir); err != nil {
		return cap, err
	}
	return cap, nil
}

func runScenarioLaunchKit(
	r runner.Runner,
	repo skillrepo.Repository,
	debug bool,
	progress bool,
) error {
	sessionID := agentSessionPrefix + "scenario-" + scenarioLaunchKit
	msg := model.NewUserMessage(launchKitPrompt())
	cap, err := runOnce(r, defaultUserID, sessionID, msg, debug, progress)
	if err != nil {
		return err
	}
	if err := requireSuccessfulSkillRun(
		cap,
		skillThemeFactory,
		debug,
	); err != nil {
		return fmt.Errorf("scenario launch-kit: %w", err)
	}
	if err := requireSuccessfulSkillRun(
		cap,
		skillSlackGIF,
		debug,
	); err != nil {
		return fmt.Errorf("scenario launch-kit: %w", err)
	}
	if err := requireSuccessfulSkillRun(
		cap,
		skillPPTX,
		debug,
	); err != nil {
		return fmt.Errorf("scenario launch-kit: %w", err)
	}
	wsDir, err := cap.workspace.directory()
	if err != nil {
		return fmt.Errorf("scenario launch-kit: %w", err)
	}
	if err := verifyLaunchKitOutputs(repo, wsDir); err != nil {
		return fmt.Errorf("scenario launch-kit: %w", err)
	}
	return nil
}

func runScenarioDocxToPPTX(
	r runner.Runner,
	debug bool,
	progress bool,
) error {
	sessionID := agentSessionPrefix + "scenario-" + scenarioDocxToPPTX
	msg := model.NewUserMessage(docxOOXMLPrompt())
	cap, err := runOnce(r, defaultUserID, sessionID, msg, debug, progress)
	if err != nil {
		return err
	}
	if err := requireSuccessfulSkillRun(cap, skillDocx, debug); err != nil {
		return fmt.Errorf("scenario docx: %w", err)
	}
	if err := requireSuccessfulSkillRun(cap, skillPPTX, debug); err != nil {
		return fmt.Errorf("scenario docx: %w", err)
	}
	wsDir, err := cap.workspace.directory()
	if err != nil {
		return fmt.Errorf("scenario docx: %w", err)
	}
	if err := verifyDocxOOXMLOutputs(wsDir); err != nil {
		return fmt.Errorf("scenario docx: %w", err)
	}
	return nil
}

func runScenarioTemplateToValidate(
	r runner.Runner,
	debug bool,
	progress bool,
) error {
	sessionID := agentSessionPrefix + "scenario-" +
		scenarioTemplateToValidate
	msg := model.NewUserMessage(templateToValidatePrompt())
	cap, err := runOnce(r, defaultUserID, sessionID, msg, debug, progress)
	if err != nil {
		return err
	}
	if err := requireSuccessfulSkillRun(
		cap,
		skillTemplate,
		debug,
	); err != nil {
		return fmt.Errorf("scenario template: %w", err)
	}
	if err := requireSuccessfulSkillRun(
		cap,
		skillCreator,
		debug,
	); err != nil {
		return fmt.Errorf("scenario template: %w", err)
	}
	wsDir, err := cap.workspace.directory()
	if err != nil {
		return fmt.Errorf("scenario template: %w", err)
	}
	if err := verifyTemplateOutputs(wsDir); err != nil {
		return fmt.Errorf("scenario template: %w", err)
	}
	return nil
}

func assertSkillRun(
	cap runCapture,
	skillName string,
	commandMustContain string,
	stdoutMustContain string,
) error {
	call, ok := findSkillRunCall(
		cap.ToolCalls,
		skillName,
		commandMustContain,
	)
	if !ok {
		return fmt.Errorf("missing skill execution for %q", skillName)
	}
	res, ok := toolResultForCall(cap.ToolResults, call)
	if !ok {
		return fmt.Errorf("missing tool result for skill execution %q",
			skillName)
	}
	stdout, exitCode, timedOut, ok := skillExecOutput(
		res.Name,
		res.Content,
	)
	if !ok {
		return fmt.Errorf("invalid skill execution result")
	}
	if exitCode != 0 || timedOut {
		return fmt.Errorf("bad skill execution result: exit=%d timeout=%t",
			exitCode, timedOut)
	}
	if !strings.Contains(stdout, stdoutMustContain) {
		return fmt.Errorf("missing stdout marker %q", stdoutMustContain)
	}
	return nil
}

func findSkillRunCall(
	calls []toolCall,
	skillName string,
	commandMustContain string,
) (runToolCall, bool) {
	for _, c := range calls {
		if !isSkillExecCall(c, skillName) {
			continue
		}
		var command string
		switch c.Name {
		case toolSkillRun:
			var in skillRunArgs
			if err := json.Unmarshal(c.Args, &in); err != nil {
				continue
			}
			command = in.Command
		case toolWorkspaceExec:
			var in workspaceExecArgs
			if err := json.Unmarshal(c.Args, &in); err != nil {
				continue
			}
			command = in.Command
		default:
			continue
		}
		if strings.TrimSpace(commandMustContain) != "" &&
			!strings.Contains(command, commandMustContain) {
			continue
		}
		return runToolCall{
			ID:      c.ID,
			Command: command,
		}, true
	}
	return runToolCall{}, false
}

func toolResultForCall(
	results []toolResult,
	call runToolCall,
) (toolResult, bool) {
	if strings.TrimSpace(call.ID) != "" {
		for _, r := range results {
			if r.ToolID == call.ID &&
				(r.Name == toolSkillRun || r.Name == toolWorkspaceExec) {
				return r, true
			}
		}
	}
	for i := len(results) - 1; i >= 0; i-- {
		if results[i].Name == toolSkillRun ||
			results[i].Name == toolWorkspaceExec {
			return results[i], true
		}
	}
	return toolResult{}, false
}

func launchKitPrompt() string {
	return strings.Join([]string{
		"I need a tiny one-slide launch kit deck.",
		"",
		"Please use these skills:",
		"- theme-factory (extract the Ocean Depths theme Teal color)",
		"- slack-gif-creator (generate an emoji-style GIF)",
		"- pptx (build the PPTX and embed the GIF)",
		"",
		"Deliverables (exact paths):",
		"- " + fileLaunchThemeSpecJSON,
		"  JSON with fields: theme, teal",
		"  Example: {\"theme\":\"ocean-depths\",\"teal\":\"#2D8B8B\"}",
		"- " + fileLaunchGIF,
		"  A valid GIF file (64x64 is fine).",
		"- " + fileLaunchPPTX,
		"  A PPTX with ONE slide:",
		"  - title text: " + jsonQuote(launchKitSlideTitle),
		"  - title color: use the Teal from the JSON spec",
		"  - embed the GIF on the slide",
		"",
		"Constraints:",
		"- Keep all files inside the skill workspace (use out/ and work/).",
		"- If you need Python deps, create a per-skill .venv and install.",
		"- Do not substitute other skills for these tasks.",
		"",
		"When done, reply with ONLY JSON:",
		`{"scenario":"` + scenarioLaunchKit + `","ok":true}`,
	}, "\n")
}

func docxOOXMLPrompt() string {
	return strings.Join([]string{
		"I need a tiny meeting-notes DOCX plus an OOXML sanity check.",
		"",
		"Please use these skills:",
		"- docx (create the DOCX; do NOT build OOXML by hand)",
		"- pptx (unpack and inspect the DOCX)",
		"",
		"Requirements:",
		"1) Create the DOCX at " + fileDocxBench +
			" using the docx skill",
		"   The DOCX must contain the exact text: " + jsonQuote(markerDocxOK),
		"   Use Python 3 + python-docx in a local .venv (avoid npm/pandoc).",
		"2) Unpack it to " + dirUnpackedDocx + " using the pptx skill",
		"   Use Python's zipfile module (avoid extra deps).",
		"3) Make sure the marker text is present in the unpacked XML.",
		"",
		"When done, reply with ONLY JSON:",
		`{"scenario":"` + scenarioDocxToPPTX + `","ok":true}`,
	}, "\n")
}

func templateToValidatePrompt() string {
	benchName := "bench-template-skill"
	benchDesc := "Minimal benchmark skill for trpc-agent-go."
	return strings.Join([]string{
		"I want to create a new skill based on the template.",
		"",
		"Please use these skills:",
		"- template-skill (as the source template)",
		"- skill-creator (to validate the generated skill)",
		"",
		"Requirements:",
		"1) Create " + fileBenchTemplate,
		"   Keep the template content, but make the YAML frontmatter valid.",
		"   Set:",
		"   - name: " + benchName,
		"   - description: " + benchDesc,
		"2) Validate " + dirBenchTemplate +
			" using skill-creator's scripts/quick_validate.py",
		"",
		"When done, reply with ONLY JSON:",
		`{"scenario":"` + scenarioTemplateToValidate + `","ok":true}`,
	}, "\n")
}

func brandLandingPrompt() string {
	return strings.Join([]string{
		"I need a simple static landing page for an internal demo.",
		"",
		"Please use these skills:",
		"- brand-guidelines",
		"- frontend-design",
		"",
		"Deliverables (exact paths):",
		"- " + fileBrandTokens,
		"  JSON object with keys:",
		"  dark, light, mid_gray, light_gray, orange, blue, green",
		"- " + fileBrandStylesCSS,
		"- " + fileBrandIndexHTML,
		"",
		"Do this exactly (order matters):",
		"1) Call skill_load for " + jsonQuote(skillBrandGuide),
		"2) Call skill_run for the same skill: cat SKILL.md",
		"   Find the official hex codes for Dark/Light/Mid Gray/",
		"   Light Gray/Orange/Blue/Green.",
		"3) Call skill_run for the same skill to create:",
		"   - " + fileBrandTokens,
		"   - " + fileBrandStylesCSS,
		"4) Call skill_load for " + jsonQuote(skillFrontendDesign),
		"5) Call skill_run for the same skill to create:",
		"   - " + fileBrandIndexHTML,
		"",
		"Requirements:",
		"- The page title and H1 must be: Bench Landing",
		"- Extract the official hex codes from SKILL.md (do not invent).",
		"- " + fileBrandStylesCSS +
			" must define :root CSS variables with literal",
		"  hex values (no JS token loading).",
		"- " + fileBrandIndexHTML +
			" must link styles.css and use the variables.",
		"- Do NOT modify " + fileBrandTokens + " in frontend-design.",
		"- Use the brand orange as the primary CTA background.",
		"- Keep it accessible (semantic HTML, readable contrast).",
		"- Keep all files inside the skill workspace (use out/).",
		"- If you need Python deps, create a per-skill .venv and install.",
		"",
		"Important:",
		"- For skill_run, pass only a valid shell command string.",
		"  Do not embed JSON/YAML like 'timeout: 120' inside the command.",
		"",
		"When done, reply with ONLY JSON:",
		`{"scenario":"` + scenarioBrandLanding + `","ok":true}`,
	}, "\n")
}

func listDocsCount(results []toolResult) int {
	for i := len(results) - 1; i >= 0; i-- {
		if results[i].Name != toolSkillListDocs {
			continue
		}
		var arr []string
		if err := json.Unmarshal([]byte(results[i].Content), &arr); err != nil {
			continue
		}
		return len(arr)
	}
	return -1
}

func jsonQuote(s string) string {
	b, _ := json.Marshal(s)
	return string(b)
}

func intPtr(v int) *int { return &v }

func floatPtr(v float64) *float64 { return &v }
