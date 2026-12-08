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
	"context"
	"fmt"
	"os"
	"sync"

	"trpc.group/trpc-go/trpc-agent-go/codeexecutor"
	localexec "trpc.group/trpc-go/trpc-agent-go/codeexecutor/local"
)

// Every benchmark scenario uses its own runner session. Observe the workspace
// handle returned for that run without depending on the backend's ID format.
type workspaceCaptureKey struct{}
type runWorkspace struct {
	mu        sync.Mutex
	path      string
	ambiguous bool
}

func (w *runWorkspace) record(path string) {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.path != "" && path != w.path {
		w.ambiguous = true
	}
	w.path = path
}

func (w *runWorkspace) directory() (string, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.ambiguous {
		return "", fmt.Errorf("executor returned multiple workspace paths for this run")
	}
	if w.path == "" {
		return "", fmt.Errorf("executor did not return a workspace path for this run")
	}
	info, err := os.Stat(w.path)
	if err != nil {
		return "", fmt.Errorf("open executor workspace: %w", err)
	}
	if !info.IsDir() {
		return "", fmt.Errorf("executor workspace is not a directory")
	}
	return w.path, nil
}

type observedExecutor struct{ *localexec.CodeExecutor }

func newObservedExecutor(root string) *observedExecutor {
	return &observedExecutor{localexec.New(localexec.WithWorkDir(root))}
}

func (e *observedExecutor) Engine() codeexecutor.Engine {
	return observedEngine{e.CodeExecutor.Engine()}
}

type observedEngine struct{ codeexecutor.Engine }

func (e observedEngine) Manager() codeexecutor.WorkspaceManager {
	return observedManager{e.Engine.Manager()}
}

type observedManager struct{ codeexecutor.WorkspaceManager }

func (m observedManager) CreateWorkspace(ctx context.Context, id string, policy codeexecutor.WorkspacePolicy) (codeexecutor.Workspace, error) {
	ws, err := m.WorkspaceManager.CreateWorkspace(ctx, id, policy)
	if capture, ok := ctx.Value(workspaceCaptureKey{}).(*runWorkspace); ok && err == nil {
		capture.record(ws.Path)
	}
	return ws, err
}
