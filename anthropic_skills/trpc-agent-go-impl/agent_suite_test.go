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
	"testing"

	"github.com/stretchr/testify/require"

	"trpc.group/trpc-go/trpc-agent-go/model"
	skillrepo "trpc.group/trpc-go/trpc-agent-go/skill"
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

func TestRunAgentDocCasesFinishesSelectedSkills(t *testing.T) {
	var skills []skillrepo.Summary
	var names []string
	for i := 1; i <= 20; i++ {
		name := fmt.Sprintf("skill-%02d", i)
		skills = append(skills, skillrepo.Summary{Name: name})
		names = append(names, name)
	}
	missingExec := errors.New("missing skill execution")
	badHeading := errors.New("heading mismatch")
	for _, tc := range []struct {
		name     string
		failures map[string]error
	}{
		{name: "all pass"},
		{name: "eleventh fails", failures: map[string]error{"skill-11": missingExec}},
		{name: "multiple failures", failures: map[string]error{"skill-11": missingExec, "skill-19": badHeading}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var visited []string
			err := runAgentDocCases(skills, false, func(name string) error {
				visited = append(visited, name)
				return tc.failures[name]
			})
			require.Equal(t, names, visited)
			if len(tc.failures) == 0 {
				require.NoError(t, err)
				return
			}
			require.ErrorContains(t, err, fmt.Sprintf("%d/20 doc cases failed", len(tc.failures)))
			for name, failure := range tc.failures {
				require.ErrorIs(t, err, failure)
				require.ErrorContains(t, err, name)
			}
		})
	}
}
