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
	"encoding/json"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
)

const defaultPreviewChars = 4000

const (
	logTruncateStringChars = 200
	logTruncateArrayItems  = 20
)

func resolveDefaultUnderParent(given string, name string) string {
	if strings.TrimSpace(given) != "" {
		return given
	}
	cwd, err := os.Getwd()
	if err != nil {
		return filepath.Join("..", name)
	}
	return filepath.Join(cwd, "..", name)
}

func setDefaultEnv(key string, val string) {
	if strings.TrimSpace(os.Getenv(key)) != "" {
		return
	}
	_ = os.Setenv(key, val)
}

func freePort() (int, error) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return 0, err
	}
	defer ln.Close()
	addr, ok := ln.Addr().(*net.TCPAddr)
	if !ok || addr == nil {
		return 0, fmt.Errorf("unexpected listener address")
	}
	return addr.Port, nil
}

// Header dumps can contain quoted values, lists, and multi-part credentials.
// A header value can span lines. Omit the remaining payload, including continuations.
var credentialHeader = regexp.MustCompile(`(?i)\b(?:proxy-authorization|authorization|(?:[a-z0-9]+[-_])*(?:api[-_]key|routing[-_]key|auth[-_]token))(?:\\?["'])?[ \t]*[:=]`)

func redactCredentials(message string) string {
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
	if header := credentialHeader.FindStringIndex(message); header != nil {
		return message[:header[1]] + " [redacted]"
	}
	return message
}

// Keep the cause for errors.Is/As while exposing only safe text to callers.
type redactedError struct {
	cause error
	text  string
}

func (e redactedError) Error() string { return e.text }
func (e redactedError) Unwrap() error { return e.cause }

func redactError(err error) error {
	raw := err.Error()
	if safe := redactCredentials(raw); safe != raw {
		return redactedError{cause: err, text: safe}
	}
	return err
}

func progressf(enabled bool, format string, args ...any) {
	if !enabled {
		return
	}
	_, _ = fmt.Fprintln(os.Stderr, redactCredentials(fmt.Sprintf(format, args...)))
}

func printTextBlock(
	enabled bool,
	debug bool,
	prefix string,
	content string,
	maxChars int,
) {
	if !enabled {
		return
	}
	// Redact before JSON formatting or preview clipping can split a secret.
	text := strings.TrimSpace(redactCredentials(content))
	if text == "" {
		return
	}

	if pretty, ok := tryPrettyJSON(text, debug); ok {
		text = pretty
	}

	if !debug {
		if clipped, truncated := previewText(text, maxChars); truncated {
			for _, line := range strings.Split(clipped, "\n") {
				progressf(enabled, "%s%s", prefix, line)
			}
			progressf(
				enabled,
				"%s... (truncated, total %d chars)",
				prefix,
				len(text),
			)
			return
		}
	}

	for _, line := range strings.Split(text, "\n") {
		progressf(enabled, "%s%s", prefix, line)
	}
}

func tryPrettyJSON(s string, debug bool) (string, bool) {
	var v any
	if err := json.Unmarshal([]byte(s), &v); err != nil {
		return "", false
	}
	if !debug {
		v = truncateJSONValue(v)
	}
	b, err := json.MarshalIndent(v, "", "  ")
	if err != nil {
		return "", false
	}
	return string(b), true
}

func truncateJSONValue(v any) any {
	switch t := v.(type) {
	case map[string]any:
		out := make(map[string]any, len(t))
		for k, vv := range t {
			out[k] = truncateJSONValue(vv)
		}
		return out
	case []any:
		if len(t) <= logTruncateArrayItems {
			out := make([]any, 0, len(t))
			for _, vv := range t {
				out = append(out, truncateJSONValue(vv))
			}
			return out
		}
		out := make([]any, 0, logTruncateArrayItems+1)
		for i := 0; i < logTruncateArrayItems; i++ {
			out = append(out, truncateJSONValue(t[i]))
		}
		out = append(out, fmt.Sprintf(
			"... (truncated, total %d items)",
			len(t),
		))
		return out
	case string:
		if len(t) <= logTruncateStringChars {
			return t
		}
		return fmt.Sprintf(
			"%s... (truncated, total %d chars)",
			t[:logTruncateStringChars],
			len(t),
		)
	default:
		return v
	}
}

func previewText(s string, maxChars int) (string, bool) {
	if maxChars <= 0 || len(s) <= maxChars {
		return s, false
	}
	return s[:maxChars], true
}

func must(err error, what string) {
	if err == nil {
		return
	}
	_, _ = fmt.Fprintf(os.Stderr, "%s: %v\n", what, err)
	os.Exit(1)
}
