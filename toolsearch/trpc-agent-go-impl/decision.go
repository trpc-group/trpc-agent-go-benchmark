//
// Tencent is pleased to support the open source community by making trpc-agent-go available.
// Copyright (C) 2026 Tencent.  All rights reserved.
// trpc-agent-go is licensed under the Apache License Version 2.0.
//
//

package main

import (
	"context"
	"time"

	"trpc.group/trpc-go/trpc-agent-go/decision"
	"trpc.group/trpc-go/trpc-agent-go/model"
)

// countingDecider records Decisions API calls separately from Responses calls.
type countingDecider struct {
	inner     decision.Decider
	collector *Collector
}

func (d *countingDecider) Decide(ctx context.Context, req decision.Request) (*decision.Response, error) {
	start := time.Now()
	response, err := d.inner.Decide(ctx, req)
	var usage *model.Usage
	if response != nil {
		usage = decisionUsage(response.Usage)
	}
	d.collector.recordSearchBackend(ctx, usage, time.Since(start), err)
	return response, err
}

func decisionUsage(u decision.Usage) *model.Usage {
	if u.InputTokens == nil && u.OutputTokens == nil && u.TotalTokens == nil {
		return nil
	}
	usage := &model.Usage{}
	if u.InputTokens != nil {
		usage.PromptTokens = int(*u.InputTokens)
	}
	if u.OutputTokens != nil {
		usage.CompletionTokens = int(*u.OutputTokens)
	}
	if u.TotalTokens != nil {
		usage.TotalTokens = int(*u.TotalTokens)
	} else {
		usage.TotalTokens = usage.PromptTokens + usage.CompletionTokens
	}
	return usage
}
