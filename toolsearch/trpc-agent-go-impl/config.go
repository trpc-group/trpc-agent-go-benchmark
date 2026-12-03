//
// Tencent is pleased to support the open source community by making trpc-agent-go available.
//
// Copyright (C) 2025 Tencent.  All rights reserved.
//
// trpc-agent-go is licensed under the Apache License Version 2.0.
//
//

package main

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

// Mode selects how tools are exposed to the model for a benchmark run.
//
// The refactored plugin no longer has an "LLM picks top-K" mode: the model
// itself calls the tool_search function against a namespace catalog. What varies
// is the query-resolution backend and how loaded tools are exposed:
//
//   - none      — no plugin; every tool is handed to the agent directly (baseline).
//   - keyword   — NewPlugin + WithToolboxes; tool_search resolves "queries" with the
//     built-in keyword matcher (the new default).
//   - embedding — as keyword, plus WithSemanticToolIndex so "queries" are ranked by
//     embedding (vector) similarity instead of keyword overlap.
//   - dispatch — as keyword, plus WithInvocationMode(DispatchToolCalls) so the
//     model sees exactly two tools (tool_search + call_tool) regardless of how many are loaded.
//   - hosted, client, client-embedding, client-decision — native Responses search.
type Mode string

const (
	ModeNone            Mode = "none"
	ModeKeywordSearch   Mode = "keyword"
	ModeEmbeddingSearch Mode = "embedding"
	ModeDispatch        Mode = "dispatch"
	ModeHosted          Mode = "hosted"
	ModeClient          Mode = "client"
	ModeClientEmbedding Mode = "client-embedding"
	ModeClientDecision  Mode = "client-decision"
)

func ParseMode(s string) (Mode, error) {
	s = strings.ToLower(strings.TrimSpace(s))
	switch s {
	case "", string(ModeKeywordSearch):
		return ModeKeywordSearch, nil
	case string(ModeNone):
		return ModeNone, nil
	case string(ModeEmbeddingSearch):
		return ModeEmbeddingSearch, nil
	case string(ModeDispatch):
		return ModeDispatch, nil
	case string(ModeHosted):
		return ModeHosted, nil
	case string(ModeClient):
		return ModeClient, nil
	case string(ModeClientEmbedding):
		return ModeClientEmbedding, nil
	case string(ModeClientDecision):
		return ModeClientDecision, nil
	default:
		return "", fmt.Errorf("invalid mode: %q (valid: none|keyword|embedding|dispatch|hosted|client|client-embedding|client-decision)", s)
	}
}

func (m Mode) nativeToolSearch() bool {
	return m == ModeHosted || m == ModeClient || m == ModeClientEmbedding || m == ModeClientDecision
}

const (
	protocolChatCompletions = "chat-completions"
	protocolResponses       = "responses"
)

type BenchmarkConfig struct {
	Protocol  string
	AppName   string
	EvalSetID string
	DataDir   string
	OutputDir string

	NumRuns       int
	ModelName     string
	Mode          Mode
	MaxTools      int
	EmbedModel    string
	DecisionModel string
}

func (c BenchmarkConfig) Validate() error {
	switch c.Protocol {
	case "", protocolChatCompletions, protocolResponses:
	default:
		return fmt.Errorf("invalid protocol: %q (valid: chat-completions|responses)", c.Protocol)
	}
	if c.Mode.nativeToolSearch() && c.Protocol != protocolResponses {
		return fmt.Errorf("%s mode requires -protocol responses", c.Mode)
	}
	if c.Mode == ModeClientDecision && strings.TrimSpace(c.DecisionModel) == "" {
		return fmt.Errorf("client-decision mode requires -decision-model")
	}
	if strings.TrimSpace(c.AppName) == "" {
		return fmt.Errorf("app name is empty")
	}
	if strings.TrimSpace(c.EvalSetID) == "" {
		return fmt.Errorf("evalset id is empty")
	}
	if c.NumRuns < 1 {
		return fmt.Errorf("num runs must be >= 1")
	}
	if strings.TrimSpace(c.ModelName) == "" {
		return fmt.Errorf("model name is empty")
	}
	if c.MaxTools < 1 {
		return fmt.Errorf("max tools must be >= 1")
	}
	if strings.TrimSpace(c.DataDir) == "" {
		return fmt.Errorf("data dir is empty")
	}
	if strings.TrimSpace(c.OutputDir) == "" {
		return fmt.Errorf("output dir is empty")
	}
	if _, err := os.Stat(c.DataDir); err != nil {
		return fmt.Errorf("data dir not found: %w", err)
	}

	// Evaluation reads user inputs from <dataDir>/<app>/<evalset>.evalset.json.
	evalsetPath := filepath.Join(c.DataDir, c.AppName, c.EvalSetID+".evalset.json")
	if _, err := os.Stat(evalsetPath); err != nil {
		return fmt.Errorf("evalset file not found: %s: %w", evalsetPath, err)
	}
	metricsPath := filepath.Join(c.DataDir, c.AppName, c.EvalSetID+".metrics.json")
	if _, err := os.Stat(metricsPath); err != nil {
		return fmt.Errorf("metrics file not found: %s: %w", metricsPath, err)
	}

	_ = filepath.Clean(c.DataDir)
	_ = filepath.Clean(c.OutputDir)
	return nil
}
