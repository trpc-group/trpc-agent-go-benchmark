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
	"sync"
	"time"

	"trpc.group/trpc-go/trpc-agent-go/agent"
	"trpc.group/trpc-go/trpc-agent-go/event"
	"trpc.group/trpc-go/trpc-agent-go/model"
	"trpc.group/trpc-go/trpc-agent-go/model/openai/sdkv3/responses"
	"trpc.group/trpc-go/trpc-agent-go/runner"
)

type ctxKeySessionID struct{}
type ctxKeyTurnIndex struct{}

type Tokens struct {
	Prompt     int `json:"prompt"`
	Completion int `json:"completion"`
	Total      int `json:"total"`
}

func (t *Tokens) AddUsage(u *model.Usage) {
	if u == nil {
		return
	}
	t.Prompt += u.PromptTokens
	t.Completion += u.CompletionTokens
	t.Total += u.TotalTokens
}

// SearchBackendStats measures calls made outside the main model's request loop.
type SearchBackendStats struct {
	Calls      int    `json:"calls"`
	Errors     int    `json:"errors"`
	UsageCalls int    `json:"usageCalls"`
	DurationMs int64  `json:"durationMs"`
	Tokens     Tokens `json:"tokens"`
}

func (s *SearchBackendStats) add(other SearchBackendStats) {
	s.Calls += other.Calls
	s.Errors += other.Errors
	s.UsageCalls += other.UsageCalls
	s.DurationMs += other.DurationMs
	s.Tokens.Prompt += other.Tokens.Prompt
	s.Tokens.Completion += other.Tokens.Completion
	s.Tokens.Total += other.Tokens.Total
}

type TurnStats struct {
	Chat          Tokens
	ToolSearch    Tokens
	SearchBackend SearchBackendStats
	Duration      time.Duration
}

type Collector struct {
	mu       sync.Mutex
	sessions map[string]*SessionStats
}

type SessionStats struct {
	NextTurn      int
	Turns         map[int]*TurnStats
	cacheRequests []prefixCacheRequest
}

func NewCollector() *Collector {
	return &Collector{sessions: make(map[string]*SessionStats)}
}

func (c *Collector) ensureSession(sessionID string) *SessionStats {
	s, ok := c.sessions[sessionID]
	if !ok {
		s = &SessionStats{Turns: make(map[int]*TurnStats)}
		c.sessions[sessionID] = s
	}
	return s
}

func (c *Collector) nextTurn(sessionID string) int {
	c.mu.Lock()
	defer c.mu.Unlock()
	s := c.ensureSession(sessionID)
	s.NextTurn++
	idx := s.NextTurn
	if _, ok := s.Turns[idx]; !ok {
		s.Turns[idx] = &TurnStats{}
	}
	return idx
}

func (c *Collector) AddChatUsage(sessionID string, turnIndex int, usage *model.Usage) {
	c.mu.Lock()
	defer c.mu.Unlock()
	s := c.ensureSession(sessionID)
	if _, ok := s.Turns[turnIndex]; !ok {
		s.Turns[turnIndex] = &TurnStats{}
	}
	s.Turns[turnIndex].Chat.AddUsage(usage)
}

func (c *Collector) AddToolSearchUsage(sessionID string, turnIndex int, usage *model.Usage) {
	c.mu.Lock()
	defer c.mu.Unlock()
	s := c.ensureSession(sessionID)
	if _, ok := s.Turns[turnIndex]; !ok {
		s.Turns[turnIndex] = &TurnStats{}
	}
	s.Turns[turnIndex].ToolSearch.AddUsage(usage)
}

func (c *Collector) recordSearchBackend(ctx context.Context, usage *model.Usage, elapsed time.Duration, err error) {
	sessionID, turnIndex, ok := sessionTurnFromContext(ctx)
	if !ok || c == nil {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	turn := c.ensureSession(sessionID).Turns[turnIndex]
	turn.SearchBackend.Calls++
	turn.SearchBackend.DurationMs += elapsed.Milliseconds()
	if err != nil {
		turn.SearchBackend.Errors++
	}
	if usage != nil {
		turn.SearchBackend.UsageCalls++
		turn.SearchBackend.Tokens.AddUsage(usage)
		turn.ToolSearch.AddUsage(usage)
	}
}

func (c *Collector) SetTurnDuration(sessionID string, turnIndex int, d time.Duration) {
	c.mu.Lock()
	defer c.mu.Unlock()
	s := c.ensureSession(sessionID)
	if _, ok := s.Turns[turnIndex]; !ok {
		s.Turns[turnIndex] = &TurnStats{}
	}
	s.Turns[turnIndex].Duration = d
}

func (c *Collector) Snapshot(sessionID string) map[int]TurnStats {
	c.mu.Lock()
	defer c.mu.Unlock()
	s := c.sessions[sessionID]
	out := make(map[int]TurnStats)
	if s == nil {
		return out
	}
	for k, v := range s.Turns {
		if v == nil {
			continue
		}
		out[k] = *v
	}
	return out
}

func (c *Collector) recordCacheRequest(sessionID string, request prefixCacheRequest) {
	c.mu.Lock()
	defer c.mu.Unlock()
	session := c.ensureSession(sessionID)
	session.cacheRequests = append(session.cacheRequests, request)
}

func (c *Collector) snapshotCacheRequests(sessionID string) []prefixCacheRequest {
	c.mu.Lock()
	defer c.mu.Unlock()
	if session := c.sessions[sessionID]; session != nil {
		return append([]prefixCacheRequest(nil), session.cacheRequests...)
	}
	return nil
}

// CountingRunner wraps a runner and collects per-turn token usage and duration.
// Token counting rule: only count events with Usage and !IsPartial to avoid streaming double-count.
type CountingRunner struct {
	base      runner.Runner
	collector *Collector
}

func NewCountingRunner(base runner.Runner, collector *Collector) *CountingRunner {
	return &CountingRunner{base: base, collector: collector}
}

func (r *CountingRunner) Run(
	ctx context.Context,
	userID string,
	sessionID string,
	message model.Message,
	runOpts ...agent.RunOption,
) (<-chan *event.Event, error) {
	turnIndex := r.collector.nextTurn(sessionID)
	ctx = context.WithValue(ctx, ctxKeySessionID{}, sessionID)
	ctx = context.WithValue(ctx, ctxKeyTurnIndex{}, turnIndex)

	start := time.Now()
	ch, err := r.base.Run(ctx, userID, sessionID, message, runOpts...)
	if err != nil {
		return nil, err
	}

	out := make(chan *event.Event)
	go func() {
		defer close(out)
		defer func() {
			r.collector.SetTurnDuration(sessionID, turnIndex, time.Since(start))
		}()
		for evt := range ch {
			if evt != nil && evt.Response != nil && evt.Response.Usage != nil && !evt.Response.IsPartial {
				// Attribute the round's usage to the tool-search bucket when this
				// LLM round's job was to invoke tool_search; otherwise it's chat.
				if responseInvokesToolSearch(evt.Response) {
					r.collector.AddToolSearchUsage(sessionID, turnIndex, evt.Response.Usage)
				} else {
					r.collector.AddChatUsage(sessionID, turnIndex, evt.Response.Usage)
				}
			}
			if !isNativeSearchResult(evt) {
				out <- evt
			}
		}
	}()

	return out, nil
}

func (r *CountingRunner) Close() error { return r.base.Close() }

// The trajectory evaluator correlates Go function calls with function results.
// A native client search is a protocol action. Its result already lives in the
// Runner's session and is measured in the HTTP trace.
func isNativeSearchResult(evt *event.Event) bool {
	if evt == nil || evt.Response == nil || evt.Response.Error != nil || len(evt.Choices) != 1 {
		return false
	}
	msg := evt.Choices[0].Message
	return msg.Role == model.RoleTool && msg.ToolName == responses.ToolSearchToolName &&
		msg.ProviderData != nil && msg.ProviderData.Protocol == "openai.responses"
}

// toolSearchToolName is the name of the meta tool the toolsearch plugin exposes
// for loading deferred tools (mirrors toolsearch.PluginName / its tool name).
// A round whose assistant message invokes it is a tool-search round, so its
// token usage is attributed to the tool-search bucket rather than chat.
const toolSearchToolName = "tool_search"

// responseInvokesToolSearch reports whether this (final, non-partial) LLM round
// produced a tool_search call. In keyword/dispatch modes tool_search is a normal
// function call the model emits; counting those rounds separately splits the
// retrieval cost out of the chat total. Note: a round that mixes tool_search
// with other calls is attributed wholly to tool-search — the plugin's policy is
// one tool_search per round, so this is exact in practice.
func responseInvokesToolSearch(rsp *model.Response) bool {
	if rsp == nil {
		return false
	}
	for _, choice := range rsp.Choices {
		for _, tc := range choice.Message.ToolCalls {
			if tc.Function.Name == toolSearchToolName {
				return true
			}
		}
	}
	return false
}

func sessionTurnFromContext(ctx context.Context) (sessionID string, turnIndex int, ok bool) {
	s, okS := ctx.Value(ctxKeySessionID{}).(string)
	ti, okT := ctx.Value(ctxKeyTurnIndex{}).(int)
	if !okS || !okT {
		return "", 0, false
	}
	return s, ti, true
}
