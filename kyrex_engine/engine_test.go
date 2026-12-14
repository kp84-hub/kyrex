package kyrex_engine

import (
	"os/exec"
	"testing"
)

func TestWorkspaceDirUsesCurrentLaunch(t *testing.T) {
	cmd := &exec.Cmd{Env: []string{"WORKSPACE_ROOT=/old", "WORKSPACE_ROOT=/current"}}
	setWorkspaceDir(cmd)
	if cmd.Dir != "/current" {
		t.Fatalf("inherited working directory won: %s", cmd.Dir)
	}
}
