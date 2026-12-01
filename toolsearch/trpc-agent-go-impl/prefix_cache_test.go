//
// Tencent is pleased to support the open source community by making trpc-agent-go available.
// Copyright (C) 2025 Tencent.  All rights reserved.
// trpc-agent-go is licensed under the Apache License Version 2.0.
//

package main

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestPrefixCacheTrace(t *testing.T) {
	collector := NewCollector()
	trace := newPrefixCacheTrace(collector)
	ctx := context.WithValue(context.Background(), ctxKeySessionID{}, "eval-session")
	observed := []struct {
		turn     int
		input    string
		response string
	}{
		{1, `{"tools":[{"type":"tool_search"}],"input":[{"type":"message","content":"initial"}]}`,
			`{"usage":{"input_tokens":1500,"input_tokens_details":{"cached_tokens":0,"cache_write_tokens":1497}},"output":[{"type":"tool_search_output"}]}`},
		{1, `{"tools":[{"type":"tool_search"}],"input":[{"type":"message","content":"initial"},{"type":"tool_search_output"}]}`,
			`{"usage":{"input_tokens":1600,"input_tokens_details":{"cached_tokens":1497,"cache_write_tokens":100}}}`},
		{2, `{"tools":[{"type":"function","name":"changed"}],"input":[{"type":"message","content":"replacement"}]}`,
			`{"usage":{"input_tokens":1650,"input_tokens_details":{"cached_tokens":0}}}`},
	}
	for _, tc := range observed {
		request := httptest.NewRequest("POST", "https://example.test/v1/responses", strings.NewReader(tc.input))
		request = request.WithContext(context.WithValue(ctx, ctxKeyTurnIndex{}, tc.turn))
		response, err := trace.observe(request, func(req *http.Request) (*http.Response, error) {
			body, err := io.ReadAll(req.Body)
			if err != nil || string(body) != tc.input {
				t.Fatalf("forwarded request = %q, %v", body, err)
			}
			return &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(strings.NewReader(tc.response))}, nil
		})
		if err != nil {
			t.Fatal(err)
		}
		body, err := io.ReadAll(response.Body)
		response.Body.Close()
		if err != nil || string(body) != tc.response {
			t.Fatalf("forwarded response = %q, %v", body, err)
		}
	}
	requests := collector.snapshotCacheRequests("eval-session")
	if len(requests) != 3 {
		t.Fatalf("got %d samples, want 3", len(requests))
	}
	if search := requests[1]; search.ToolsChanged || search.InputPrefixChanged ||
		search.PreviousSearchInputTokens == nil || *search.PreviousSearchInputTokens != 1500 {
		t.Fatalf("unexpected search continuation: %+v", search)
	}
	if !requests[2].ToolsChanged || !requests[2].InputPrefixChanged {
		t.Fatalf("missed prefix changes: %+v", requests[2])
	}
	var summary prefixCacheSummary
	summary.addSession(requests)
	if summary.Warm.Requests != 2 || summary.Warm.InputTokens != 3250 || summary.Warm.CachedTokens != 1497 {
		t.Fatalf("unexpected warm totals: %+v", summary.Warm)
	}
	if summary.AfterNativeSearchReuse == nil || *summary.AfterNativeSearchReuse != 1497.0/1500 {
		t.Fatalf("unexpected search reuse: %+v", summary.AfterNativeSearch)
	}
	if summary.AfterToolMenuChange.Requests != 1 || summary.AfterToolMenuChange.CachedTokens != 0 {
		t.Fatalf("unexpected changed-menu totals: %+v", summary.AfterToolMenuChange)
	}
}

func TestMissingCacheUsageIsNotZero(t *testing.T) {
	input := 1500
	zero := 0
	var summary prefixCacheSummary
	summary.addSession([]prefixCacheRequest{
		{Status: http.StatusOK, InputTokens: &input, CachedTokens: &zero},
		{Status: http.StatusOK, InputTokens: &input},
	})
	if summary.Warm.Requests != 1 || summary.Warm.UsageRequests != 0 || summary.WarmHitRate != nil {
		t.Fatalf("missing provider usage reported as a hit rate: %+v", summary.Warm)
	}
}
