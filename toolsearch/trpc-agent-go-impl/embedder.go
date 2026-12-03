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
	"time"

	"trpc.group/trpc-go/trpc-agent-go/knowledge/embedder"
	"trpc.group/trpc-go/trpc-agent-go/model"
)

// countingEmbedder records embedding calls and usage in the current benchmark turn.
type countingEmbedder struct {
	inner     embedder.Embedder
	collector *Collector
}

func newCountingEmbedder(inner embedder.Embedder, collector *Collector) *countingEmbedder {
	return &countingEmbedder{inner: inner, collector: collector}
}

func (e *countingEmbedder) GetEmbedding(ctx context.Context, text string) ([]float64, error) {
	vec, _, err := e.GetEmbeddingWithUsage(ctx, text)
	return vec, err
}

func (e *countingEmbedder) GetEmbeddingWithUsage(
	ctx context.Context,
	text string,
) ([]float64, map[string]any, error) {
	start := time.Now()
	vec, usage, err := e.inner.GetEmbeddingWithUsage(ctx, text)
	e.collector.recordSearchBackend(ctx, embeddingUsage(usage), time.Since(start), err)
	return vec, usage, err
}

func (e *countingEmbedder) GetDimensions() int { return e.inner.GetDimensions() }

// embeddingUsage normalizes the embedder's token counts for the report.
func embeddingUsage(m map[string]any) *model.Usage {
	if m["prompt_tokens"] == nil && m["total_tokens"] == nil {
		return nil
	}
	usage := &model.Usage{
		PromptTokens: usageTokens(m["prompt_tokens"]),
		TotalTokens:  usageTokens(m["total_tokens"]),
	}
	// Some embedding backends only report total_tokens; mirror it into prompt so
	// the split stays meaningful.
	if usage.PromptTokens == 0 && usage.TotalTokens > 0 {
		usage.PromptTokens = usage.TotalTokens
	}
	if usage.TotalTokens == 0 && usage.PromptTokens > 0 {
		usage.TotalTokens = usage.PromptTokens
	}
	return usage
}

// usageTokens coerces an embedder usage value (int / int64 / float64) to int.
func usageTokens(v any) int {
	switch n := v.(type) {
	case int:
		return n
	case int64:
		return int(n)
	case float64:
		return int(n)
	default:
		return 0
	}
}

var _ embedder.Embedder = (*countingEmbedder)(nil)
