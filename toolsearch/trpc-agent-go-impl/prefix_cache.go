//
// Tencent is pleased to support the open source community by making trpc-agent-go available.
// Copyright (C) 2025 Tencent.  All rights reserved.
// trpc-agent-go is licensed under the Apache License Version 2.0.
//

package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"io"
	"net/http"
	"sync"

	"github.com/openai/openai-go/v3/option"
)

type prefixCacheRequest struct {
	Turn                      int    `json:"turn"`
	Status                    int    `json:"status"`
	InputTokens               *int   `json:"inputTokens,omitempty"`
	CachedTokens              *int   `json:"cachedTokens,omitempty"`
	CacheWriteTokens          *int   `json:"cacheWriteTokens,omitempty"`
	NativeSearchOutputs       int    `json:"nativeSearchOutputs"`
	ClientSearchOutputs       int    `json:"clientSearchOutputs,omitempty"`
	ToolsChanged              bool   `json:"toolsChanged"`
	InputPrefixChanged        bool   `json:"inputPrefixChanged"`
	PreviousSearchInputTokens *int   `json:"previousSearchInputTokens,omitempty"`
	CaptureError              string `json:"captureError,omitempty"`
}

type cacheTotals struct {
	Requests                int `json:"requests"`
	UsageRequests           int `json:"usageRequests"`
	HitRequests             int `json:"hitRequests"`
	InputTokens             int `json:"inputTokens"`
	CachedTokens            int `json:"cachedTokens"`
	UncachedTokens          int `json:"uncachedTokens"`
	CacheWriteTokens        int `json:"cacheWriteTokens"`
	CacheWriteUsageRequests int `json:"cacheWriteUsageRequests"`
}

func (t *cacheTotals) add(r prefixCacheRequest) {
	t.Requests++
	if r.Status != http.StatusOK || r.InputTokens == nil || r.CachedTokens == nil {
		return
	}
	t.UsageRequests++
	t.InputTokens += *r.InputTokens
	t.CachedTokens += *r.CachedTokens
	if *r.CachedTokens > 0 {
		t.HitRequests++
	}
	t.UncachedTokens += *r.InputTokens - *r.CachedTokens
	if r.CacheWriteTokens != nil {
		t.CacheWriteTokens += *r.CacheWriteTokens
		t.CacheWriteUsageRequests++
	}
}

func (t cacheTotals) hitRate() *float64 {
	if t.InputTokens == 0 || t.Requests != t.UsageRequests {
		return nil
	}
	rate := float64(t.CachedTokens) / float64(t.InputTokens)
	return &rate
}

type prefixCacheSummary struct {
	All                       cacheTotals `json:"all"`
	Warm                      cacheTotals `json:"warm"`
	AfterToolMenuChange       cacheTotals `json:"afterToolMenuChange"`
	AfterNativeSearch         cacheTotals `json:"afterNativeSearch"`
	PreviousSearchInputTokens int         `json:"previousSearchInputTokens"`
	NativeSearchOutputs       int         `json:"nativeSearchOutputs"`
	ClientSearchOutputs       int         `json:"clientSearchOutputs,omitempty"`
	ToolsChanges              int         `json:"toolsChanges"`
	InputPrefixChanges        int         `json:"inputPrefixChanges"`
	WarmHitRate               *float64    `json:"warmHitRate,omitempty"`
	AfterNativeSearchReuse    *float64    `json:"afterNativeSearchReuse,omitempty"`
}

func (s *prefixCacheSummary) addSession(requests []prefixCacheRequest) {
	for index, r := range requests {
		s.All.add(r)
		if index > 0 {
			s.Warm.add(r)
		}
		if r.ToolsChanged {
			s.ToolsChanges++
			s.AfterToolMenuChange.add(r)
		}
		if r.InputPrefixChanged {
			s.InputPrefixChanges++
		}
		s.NativeSearchOutputs += r.NativeSearchOutputs
		s.ClientSearchOutputs += r.ClientSearchOutputs
		if r.PreviousSearchInputTokens != nil {
			s.AfterNativeSearch.add(r)
			s.PreviousSearchInputTokens += *r.PreviousSearchInputTokens
		}
	}
	s.WarmHitRate = s.Warm.hitRate()
	if s.PreviousSearchInputTokens > 0 && s.AfterNativeSearch.UsageRequests == s.AfterNativeSearch.Requests {
		reuse := float64(s.AfterNativeSearch.CachedTokens) / float64(s.PreviousSearchInputTokens)
		s.AfterNativeSearchReuse = &reuse
	} else {
		s.AfterNativeSearchReuse = nil
	}
}

type wireItemHeader struct {
	Type      string `json:"type"`
	Execution string `json:"execution"`
	CallID    string `json:"call_id"`
}

type previousRequest struct {
	clientSearchCalls []string
	tools             [sha256.Size]byte
	input             [][sha256.Size]byte
	sample            prefixCacheRequest
}

// prefixCacheTrace observes the serialized Responses request and API usage.
// It retains hashes of tool declarations and input items, plus pending client
// search IDs for correlation. None of the request contents go into the report.
type prefixCacheTrace struct {
	mu        sync.Mutex
	previous  map[string]previousRequest
	collector *Collector
}

func newPrefixCacheTrace(collector *Collector) *prefixCacheTrace {
	return &prefixCacheTrace{previous: make(map[string]previousRequest), collector: collector}
}

func (t *prefixCacheTrace) observe(req *http.Request, next option.MiddlewareNext) (*http.Response, error) {
	sessionID, turn, ok := sessionTurnFromContext(req.Context())
	if !ok || req.Method != http.MethodPost || req.Body == nil {
		return next(req)
	}

	data, err := io.ReadAll(req.Body)
	req.Body.Close()
	if err != nil {
		return nil, err
	}
	req.Body = io.NopCloser(bytes.NewReader(data))
	var wire struct {
		Tools json.RawMessage   `json:"tools"`
		Input []json.RawMessage `json:"input"`
	}
	current := previousRequest{sample: prefixCacheRequest{Turn: turn}}
	var clientOutputs map[string]struct{}
	requestDecoded := json.Unmarshal(data, &wire) == nil
	if requestDecoded {
		current.tools = sha256.Sum256(wire.Tools)
		for _, item := range wire.Input {
			current.input = append(current.input, sha256.Sum256(item))
			var header wireItemHeader
			if json.Unmarshal(item, &header) == nil && header.Type == "tool_search_output" && header.Execution == "client" && header.CallID != "" {
				if clientOutputs == nil {
					clientOutputs = make(map[string]struct{})
				}
				clientOutputs[header.CallID] = struct{}{}
			}
		}
	} else {
		current.sample.CaptureError = "request decode failed"
	}

	resp, err := next(req)
	if err != nil {
		current.sample.CaptureError = "request failed"
	} else if resp == nil || resp.Body == nil {
		current.sample.CaptureError = "response body unavailable"
	} else {
		current.sample.Status = resp.StatusCode
		if resp.StatusCode == http.StatusOK {
			err = observeResponse(resp, &current)
		}
	}
	t.record(sessionID, current, requestDecoded, clientOutputs)
	return resp, err
}

func observeResponse(resp *http.Response, current *previousRequest) error {
	sample := &current.sample
	data, err := io.ReadAll(resp.Body)
	resp.Body.Close()
	if err != nil {
		sample.CaptureError = "response read failed"
		return err
	}
	resp.Body = io.NopCloser(bytes.NewReader(data))
	var wire struct {
		Usage struct {
			Input   *int `json:"input_tokens"`
			Details struct {
				Cached *int `json:"cached_tokens"`
				Write  *int `json:"cache_write_tokens"`
			} `json:"input_tokens_details"`
		} `json:"usage"`
		Output []wireItemHeader `json:"output"`
	}
	if json.Unmarshal(data, &wire) != nil {
		sample.CaptureError = "response decode failed"
		return nil
	}
	sample.InputTokens = wire.Usage.Input
	sample.CachedTokens = wire.Usage.Details.Cached
	sample.CacheWriteTokens = wire.Usage.Details.Write
	for _, item := range wire.Output {
		switch {
		case item.Type == "tool_search_output" && item.Execution != "client":
			sample.NativeSearchOutputs++
		case item.Type == "tool_search_call" && item.Execution == "client" && item.CallID != "":
			current.clientSearchCalls = append(current.clientSearchCalls, item.CallID)
		}
	}
	return nil
}

func (t *prefixCacheTrace) record(sessionID string, current previousRequest, requestDecoded bool, clientOutputs map[string]struct{}) {
	t.mu.Lock()
	defer t.mu.Unlock()
	if previous, ok := t.previous[sessionID]; ok {
		if requestDecoded {
			current.sample.ToolsChanged = previous.tools != current.tools
			current.sample.InputPrefixChanged = !hasPrefix(current.input, previous.input)
		}
		if previous.sample.Turn == current.sample.Turn {
			for _, callID := range previous.clientSearchCalls {
				if _, ok := clientOutputs[callID]; ok {
					current.sample.ClientSearchOutputs++
				}
			}
			if previous.sample.NativeSearchOutputs > 0 || current.sample.ClientSearchOutputs > 0 {
				current.sample.PreviousSearchInputTokens = previous.sample.InputTokens
			}
		}
	}
	if requestDecoded {
		t.previous[sessionID] = current
	} else {
		delete(t.previous, sessionID)
	}
	t.collector.recordCacheRequest(sessionID, current.sample)
}

func hasPrefix(input, prefix [][sha256.Size]byte) bool {
	if len(prefix) > len(input) {
		return false
	}
	for i, item := range prefix {
		if input[i] != item {
			return false
		}
	}
	return true
}
