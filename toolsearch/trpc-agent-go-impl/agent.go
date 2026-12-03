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
	"context"
	"crypto/sha256"
	"fmt"
	"os"
	"strings"
	"time"

	"github.com/openai/openai-go/v3/option"

	"trpc.group/trpc-go/trpc-agent-go-benchmark/toolsearch/trpc-agent-go-impl/toolboxs"
	"trpc.group/trpc-go/trpc-agent-go/agent/llmagent"
	"trpc.group/trpc-go/trpc-agent-go/model"
	"trpc.group/trpc-go/trpc-agent-go/model/openai"
	"trpc.group/trpc-go/trpc-agent-go/model/openai/sdkv3/decisions"
	"trpc.group/trpc-go/trpc-agent-go/model/openai/sdkv3/responses"
	responsestoolsearch "trpc.group/trpc-go/trpc-agent-go/model/openai/sdkv3/responses/toolsearch"
	"trpc.group/trpc-go/trpc-agent-go/plugin"
	"trpc.group/trpc-go/trpc-agent-go/plugin/toolsearch"
	"trpc.group/trpc-go/trpc-agent-go/runner"
	"trpc.group/trpc-go/trpc-agent-go/session/inmemory"
	"trpc.group/trpc-go/trpc-agent-go/tool"
	"trpc.group/trpc-go/trpc-agent-go/tool/deferred"

	openaiembedder "trpc.group/trpc-go/trpc-agent-go/knowledge/embedder/openai"
	vectorinmemory "trpc.group/trpc-go/trpc-agent-go/knowledge/vectorstore/inmemory"
)

// baselineInstruction is used by the `none` mode: every tool is advertised
// directly, so there is no catalog to browse and no tool_search step.
const baselineInstruction = "You MUST use the provided tools to answer the user's request. " +
	"Choose the single most appropriate tool, call it exactly once, then answer using its result. " +
	"Do NOT call additional tools after you have the result, and never ask clarifying questions. " +
	"Treat the tool's returned result as authoritative and final."

// searchInstruction is used by the tool_search modes (keyword/embedding/dispatch).
// It carries the {deferred_tools_section} placeholder the plugin replaces with
// the toolbox catalog on every model turn, plus the tool-use policy from the
// plugin's accuracy test: always call tool_search first, prefer an exact tool
// name when the catalog shows one, otherwise pick the matching namespace and
// issue bilingual keyword queries.
const searchInstruction = `You are a helpful AI assistant.

Tool-use policy (MANDATORY, applies to every user turn):
1. NEVER ask the user clarifying questions. Whatever the user asks you to do,
   immediately call the tool_search function to load the matching tool(s).
   Do NOT reply with plain prose saying "I cannot do that" — always call
   tool_search first without hesitation.
2. If a tool name in the catalog obviously matches the user's intent, pass it
   directly via tool_names.
3. Otherwise, pick the namespace from the catalog whose description best matches
   the user's intent and issue keyword queries in BOTH Chinese and English.
4. Only after the tool is loaded, call it. Never fabricate tool output.
5. Call exactly ONE deferred tool per request. Once it returns, treat its result
   as authoritative and answer immediately — do NOT call more tools or search again.

{deferred_tools_section}
`

// NewInstrumentedRunner builds the benchmark runner for the configured mode.
// It records model usage, search backend usage, and per-turn wall time.
func NewInstrumentedRunner(cfg BenchmarkConfig, collector *Collector) (runner.Runner, error) {
	var agentOptions []llmagent.Option
	agentTools, instruction := agentToolsAndInstruction(cfg)
	var chatModel model.Model
	if cfg.Protocol == protocolResponses {
		trace := newPrefixCacheTrace(collector)
		options := []responses.Option{responses.WithOpenAIOptions(option.WithMiddleware(trace.observe), option.WithMaxRetries(0))}
		switch cfg.Mode {
		case ModeHosted:
			options = append(options, responses.WithHostedToolSearch())
		case ModeClient:
			keyword := responsestoolsearch.NewKeyword(responsestoolsearch.WithKeywordMaxResults(cfg.MaxTools))
			options = append(options, responses.WithClientToolSearch(keyword))
		case ModeClientEmbedding:
			embedOpts := []openaiembedder.Option{openaiembedder.WithModel(cfg.EmbedModel), openaiembedder.WithMaxRetries(0)}
			if key := strings.TrimSpace(os.Getenv("EMBEDDING_API_KEY")); key != "" {
				embedOpts = append(embedOpts, openaiembedder.WithAPIKey(key))
			}
			if baseURL := strings.TrimSpace(os.Getenv("EMBEDDING_BASE_URL")); baseURL != "" {
				embedOpts = append(embedOpts, openaiembedder.WithBaseURL(baseURL))
			}
			emb := newCountingEmbedder(openaiembedder.New(embedOpts...), collector)
			handler, err := responsestoolsearch.NewSemantic(emb, responsestoolsearch.WithSemanticMaxResults(cfg.MaxTools))
			if err != nil {
				return nil, fmt.Errorf("create semantic search handler: %w", err)
			}
			options = append(options, responses.WithClientToolSearch(handler))
		case ModeClientDecision:
			handler, err := newDecisionSearch(cfg, collector)
			if err != nil {
				return nil, err
			}
			options = append(options, responses.WithClientToolSearch(handler))
		}
		if cfg.Mode.nativeToolSearch() {
			for _, tl := range toolboxs.DefaultTools() {
				agentTools = append(agentTools, deferred.Tool(tl))
			}
			var sets []tool.ToolSet
			for _, box := range toolboxs.Toolboxes() {
				sets = append(sets, deferred.ToolSet(deferredToolSet{box}))
			}
			agentOptions = append(agentOptions, llmagent.WithToolSets(sets))
		}
		chatModel = responses.New(cfg.ModelName, options...)
		runKey := time.Now().UnixNano()
		callbacks := model.NewCallbacks().RegisterBeforeModel(model.BeforeModelCallbackStructured(
			func(ctx context.Context, args *model.BeforeModelArgs) (*model.BeforeModelResult, error) {
				sessionID, _, ok := sessionTurnFromContext(ctx)
				if ok && args.Request != nil {
					if args.Request.ExtraFields == nil {
						args.Request.ExtraFields = make(map[string]any)
					}
					key := sha256.Sum256([]byte(fmt.Sprintf("%d:%s", runKey, sessionID)))
					args.Request.ExtraFields["prompt_cache_key"] = fmt.Sprintf("toolbench-%x", key[:16])
				}
				return nil, nil
			},
		))
		agentOptions = append(agentOptions, llmagent.WithModelCallbacks(callbacks))
	} else {
		chatModel = openai.New(cfg.ModelName)
	}
	options := append(agentOptions,
		llmagent.WithModel(chatModel),
		llmagent.WithTools(agentTools),
		llmagent.WithInstruction(instruction),
		llmagent.WithDescription("Benchmark agent for tool search evaluation"),
		llmagent.WithGenerationConfig(model.GenerationConfig{Stream: false}),
	)
	ag := llmagent.New("toolsearch-benchmark-agent", options...)

	plugins, err := buildPlugins(cfg, collector)
	if err != nil {
		return nil, err
	}
	base := runner.NewRunner(cfg.AppName, ag,
		runner.WithSessionService(inmemory.NewSessionService()),
		runner.WithPlugins(plugins...),
	)
	return NewCountingRunner(base, collector), nil
}

func newDecisionSearch(cfg BenchmarkConfig, collector *Collector) (responses.ToolSearchHandler, error) {
	var opts []option.RequestOption
	if key := strings.TrimSpace(os.Getenv("DECISION_API_KEY")); key != "" {
		opts = append(opts, option.WithAPIKey(key))
	}
	if baseURL := strings.TrimSpace(os.Getenv("DECISION_BASE_URL")); baseURL != "" {
		opts = append(opts, option.WithBaseURL(baseURL))
	}
	d, err := decisions.New(cfg.DecisionModel, opts...)
	if err != nil {
		return nil, fmt.Errorf("create decisions client: %w", err)
	}
	handler, err := responsestoolsearch.NewDecision(
		&countingDecider{inner: d, collector: collector},
		responsestoolsearch.WithDecisionMaxResults(cfg.MaxTools),
	)
	if err != nil {
		return nil, fmt.Errorf("create decision search handler: %w", err)
	}
	return handler, nil
}

type deferredToolSet struct{ toolsearch.Toolbox }

func (s deferredToolSet) Name() string                      { return s.Toolbox.Name }
func (s deferredToolSet) Description() string               { return s.Toolbox.Description }
func (s deferredToolSet) Tools(context.Context) []tool.Tool { return s.Toolbox.Tools }
func (s deferredToolSet) Close() error                      { return nil }

// agentToolsAndInstruction returns the tools advertised on the agent itself and
// the system instruction for the mode. In `none` mode the agent carries the
// entire catalog. Native search uses the same instruction and registers its
// deferred tools separately. Plugin modes include the catalog placeholder.
func agentToolsAndInstruction(cfg BenchmarkConfig) ([]tool.Tool, string) {
	if cfg.Mode == ModeNone {
		return toolboxs.AllTools(), baselineInstruction
	}
	if cfg.Mode.nativeToolSearch() {
		return toolboxs.PresetTools(), baselineInstruction
	}
	return toolboxs.PresetTools(), searchInstruction
}

// buildPlugins wires the toolsearch plugin for the keyword, embedding, and
// dispatch modes.
func buildPlugins(cfg BenchmarkConfig, collector *Collector) ([]plugin.Plugin, error) {
	if cfg.Mode == ModeNone || cfg.Mode.nativeToolSearch() {
		return nil, nil
	}

	opts := []toolsearch.Option{
		toolsearch.WithToolboxes(toolboxs.Toolboxes()),
		toolsearch.WithDeferredTools(toolboxs.DefaultTools()),
		toolsearch.WithMaxResults(cfg.MaxTools),
		toolsearch.WithCatalogInDescription(false),
	}

	switch cfg.Mode {
	case ModeKeywordSearch:
		// Built-in keyword matching (plugin default) — no extra options.
	case ModeDispatch:
		// Collapse the loaded toolset behind tool_search + call_tool.
		opts = append(opts, toolsearch.WithInvocationMode(toolsearch.DispatchToolCalls))
	case ModeEmbeddingSearch:
		// Wrap the embedder so its token usage lands in the tool-search bucket.
		emb := newCountingEmbedder(
			openaiembedder.New(openaiembedder.WithModel(cfg.EmbedModel)),
			collector,
		)

		semanticIndex, err := toolsearch.NewSemanticToolIndex(
			emb,
			toolsearch.WithVectorStore(vectorinmemory.New()),
		)
		if err != nil {
			return nil, fmt.Errorf("create semantic tool index: %w", err)
		}
		// WithFailOpen keeps tools reachable if embedding fails mid-run.
		opts = append(opts,
			toolsearch.WithSemanticToolIndex(semanticIndex),
			toolsearch.WithEmbeddingFailOpen(),
		)
	default:
		return nil, fmt.Errorf("unknown mode: %s", cfg.Mode)
	}

	tp := toolsearch.New(toolboxs.PresetTools(), opts...)
	return []plugin.Plugin{tp}, nil
}
