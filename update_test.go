package main

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func TestUpdateNoticeChecksInstallationOnly(t *testing.T) {
	home := t.TempDir()
	git := func(dir string, args ...string) string {
		t.Helper()
		cmd := exec.Command("git", args...)
		cmd.Dir = dir
		cmd.Env = installEnv()
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("%v: %s (%v)", args, out, err)
		}
		return strings.TrimSpace(string(out))
	}
	upstream := filepath.Join(home, "upstream")
	git(home, "init", "-q", "-b", "main", upstream)
	commit := func() {
		git(upstream, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "change", "--allow-empty")
	}
	commit()
	git(home, "clone", "-q", upstream, "kyrex")
	repo := filepath.Join(home, "kyrex")
	old := git(repo, "rev-parse", "HEAD")
	t.Setenv("GIT_DIR", filepath.Join(upstream, ".git"))
	check := func(want string) {
		t.Helper()
		got := updateNotice(context.Background(), home, old)
		if got != want {
			t.Fatalf("got %q, want %q", got, want)
		}
	}
	check("")
	commit()
	check("Kyrex is 1 commit behind. Run kx --update")
	commit()
	check("Kyrex is 2 commits behind. Run kx --update")
	if git(repo, "rev-parse", "HEAD") != old {
		t.Fatal("automatic check moved HEAD")
	}
	git(repo, "merge", "--ff-only", "origin/main")
	check("Kyrex binary is behind. Run kx --update")
	git(repo, "remote", "set-url", "origin", filepath.Join(home, "missing"))
	check("Kyrex update check unavailable")
}

func TestUpdateFailurePersistsUntilSuccess(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("PATH", home)
	if err := os.MkdirAll(filepath.Join(home, "kyrex", ".git"), 0700); err != nil {
		t.Fatal(err)
	}
	for _, stage := range []string{"git pull", "pip install", "go build"} {
		name, _, _ := strings.Cut(stage, " ")
		file := filepath.Join(home, name)
		if err := os.WriteFile(file, []byte("#!/bin/sh\nexit 1\n"), 0700); err != nil {
			t.Fatal(err)
		}
		if err := runUpdate(); err == nil || !strings.Contains(err.Error(), stage) {
			t.Fatalf("failure: %v", err)
		}
		if got := updateNotice(context.Background(), home, ""); !strings.Contains(got, stage) {
			t.Fatal(got)
		}
		if err := os.WriteFile(file, []byte("#!/bin/sh\nexit 0\n"), 0700); err != nil {
			t.Fatal(err)
		}
	}
	if err := runUpdate(); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(updateFailurePath(home)); !os.IsNotExist(err) {
		t.Fatal("stale update warning")
	}
}
