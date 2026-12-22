//
// Tencent is pleased to support the open source community by making trpc-agent-go available.
// Copyright (C) 2026 Tencent.  All rights reserved.
// trpc-agent-go is licensed under the Apache License Version 2.0.
//
//

package main

import (
	"context"
	"errors"
	"testing"
	"time"

	"trpc.group/trpc-go/trpc-agent-go/model"
)

func TestSearchBackendUsageIsTrackedSeparately(t *testing.T) {
	c := NewCollector()
	turn := c.nextTurn("session")
	ctx := context.WithValue(context.Background(), ctxKeySessionID{}, "session")
	ctx = context.WithValue(ctx, ctxKeyTurnIndex{}, turn)

	c.AddChatUsage("session", turn, &model.Usage{PromptTokens: 200, TotalTokens: 200})
	c.AddToolSearchUsage("session", turn, &model.Usage{PromptTokens: 100, TotalTokens: 100})
	c.recordSearchBackend(ctx, &model.Usage{PromptTokens: 30, TotalTokens: 30}, 3*time.Millisecond, nil)
	c.recordSearchBackend(ctx, nil, 2*time.Millisecond, errors.New("backend unavailable"))

	stats := c.Snapshot("session")[turn]
	want := SearchBackendStats{Calls: 2, Errors: 1, UsageCalls: 1, DurationMs: 5, Tokens: Tokens{Prompt: 30, Total: 30}}
	if stats.SearchBackend != want {
		t.Fatalf("search backend stats = %+v, want %+v", stats.SearchBackend, want)
	}
	if stats.Chat.Total != 200 || stats.ToolSearch.Total != 130 {
		t.Fatalf("chat tokens = %d, search tokens = %d", stats.Chat.Total, stats.ToolSearch.Total)
	}
}
