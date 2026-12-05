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
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"testing"

	"github.com/stretchr/testify/require"

	"trpc.group/trpc-go/trpc-agent-go/model"
)

func TestAccumulateUsage_DedupByResponseID(t *testing.T) {
	totals := usageTotals{}
	seen := make(map[string]struct{})
	resp := &model.Response{
		ID: "r1",
		Usage: &model.Usage{
			PromptTokens:     1,
			CompletionTokens: 2,
			TotalTokens:      3,
		},
	}

	accumulateUsage(&totals, resp, seen)
	accumulateUsage(&totals, resp, seen)

	require.Equal(t, 1, totals.Steps)
	require.Equal(t, 1, totals.PromptTokens)
	require.Equal(t, 2, totals.CompletionTokens)
	require.Equal(t, 3, totals.TotalTokens)
}

func TestAccumulateUsage_EmptyIDCountsEveryTime(t *testing.T) {
	totals := usageTotals{}
	seen := make(map[string]struct{})
	resp := &model.Response{
		Usage: &model.Usage{
			PromptTokens:     1,
			CompletionTokens: 1,
			TotalTokens:      2,
		},
	}

	accumulateUsage(&totals, resp, seen)
	accumulateUsage(&totals, resp, seen)

	require.Equal(t, 2, totals.Steps)
	require.Equal(t, 2, totals.PromptTokens)
	require.Equal(t, 2, totals.CompletionTokens)
	require.Equal(t, 4, totals.TotalTokens)
}

func TestIsSkillExecCallWorkspaceExecByCommandPath(t *testing.T) {
	call := toolCall{
		Name: toolWorkspaceExec,
		Args: json.RawMessage(
			`{"command":"grep -E '^[[:space:]]*#' ` +
				`skills/academy-guide/SKILL.md | head -n 1"}`,
		),
	}

	require.True(t, isSkillExecCall(call, "academy-guide"))
	require.False(t, isSkillExecCall(call, "academy-guide-extra"))
	require.False(t, isSkillExecCall(call, "pdf"))
}

func TestSkillExecToolPrefersSkillRun(t *testing.T) {
	calls := []toolCall{
		{
			Name: toolWorkspaceExec,
			Args: json.RawMessage(
				`{"command":"cat skills/academy-guide/SKILL.md"}`,
			),
		},
		{
			Name: toolSkillRun,
			Args: json.RawMessage(
				`{"skill":"academy-guide","command":"cat SKILL.md"}`,
			),
		},
	}

	require.Equal(t, toolSkillRun, skillExecTool(calls, "academy-guide"))
	require.Equal(
		t,
		toolWorkspaceExec,
		skillExecTool(calls[:1], "academy-guide"),
	)
}

func TestAgentCasesFinishBeforeReturningFailure(t *testing.T) {
	for _, tc := range []struct {
		name    string
		failAt  map[int]bool
		errorAt map[int]bool
	}{
		{"all pass", nil, nil},
		{"doc extra and composed failures", map[int]bool{10: true, 20: true, 21: true, 23: true}, nil},
		{"last case fails", map[int]bool{24: true}, nil},
		{"quality and execution failures", map[int]bool{1: true}, map[int]bool{2: true}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			root := t.TempDir()
			yes, no := true, false
			var expected []agentCaseResult
			for i := 1; i <= 20; i++ {
				expected = append(expected, agentCaseResult{"doc", fmt.Sprintf("skill-%02d", i), &yes})
			}
			expected = append(expected, agentCaseResult{"extra", skillInternalComms, &yes})
			for _, name := range []string{scenarioBrandLanding, scenarioLaunchKit, scenarioDocxToPPTX, scenarioTemplateToValidate} {
				expected = append(expected, agentCaseResult{"composed", name, &yes})
			}
			var cases []agentCase
			var visited []int
			var causes []error
			for i, row := range expected {
				i := i
				var cause error
				if tc.failAt[i] {
					cause = errors.New(row.Name)
					cause = mismatchf("wrong result: %w", cause)
					if len(tc.errorAt) == 0 {
						causes = append(causes, cause)
					}
					expected[i].Passed = &no
				} else if tc.errorAt[i] {
					cause = errors.New("model unavailable")
					causes = append(causes, cause)
					expected[i].Passed = nil
				}
				cases = append(cases, agentCase{row.Group, row.Name, func() error {
					visited = append(visited, i)
					return cause
				}})
			}
			err := runAgentCases(cases, root, false)
			require.Equal(t, len(causes) == 0, err == nil)
			var quality *suiteQualityFailure
			require.Equal(t, len(tc.failAt) > 0 && len(tc.errorAt) == 0, errors.As(err, &quality))
			for _, cause := range causes {
				require.ErrorIs(t, err, cause)
			}
			require.Len(t, visited, len(expected))
			for i, v := range visited {
				require.Equal(t, i, v)
			}
			raw, err := os.ReadFile(filepath.Join(root, "agent-cases.json"))
			require.NoError(t, err)
			var results []agentCaseResult
			require.NoError(t, json.Unmarshal(raw, &results))
			require.Equal(t, expected, results)
		})
	}
}
