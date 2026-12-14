package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime/debug"
	"strconv"
	"strings"
	"time"
)

// Git hooks can launch a terminal with a parent project's Git environment.
// Keep both the automatic check and the installer anchored to ~/kyrex.
func installEnv() []string {
	var env []string
	for _, entry := range os.Environ() {
		key, _, _ := strings.Cut(entry, "=")
		switch key {
		case "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX":
			continue
		}
		env = append(env, entry)
	}
	return env
}

func updateFailurePath(home string) string {
	return filepath.Join(home, ".local", "state", "kyrex", "update-failure")
}

func checkUpdate() string {
	home, err := os.UserHomeDir()
	if err != nil {
		return ""
	}
	revision := ""
	if info, ok := debug.ReadBuildInfo(); ok {
		for _, setting := range info.Settings {
			if setting.Key == "vcs.revision" {
				revision = setting.Value
			}
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), 6*time.Second)
	defer cancel()
	return updateNotice(ctx, home, revision)
}

func updateNotice(ctx context.Context, home, revision string) string {
	if data, err := os.ReadFile(updateFailurePath(home)); err == nil {
		switch stage := string(data); stage {
		case "git pull", "pip install", "go build", "setup":
			return "Last update failed at " + stage + ". Retry kx --update"
		}
	}
	repo := filepath.Join(home, "kyrex")
	if _, err := os.Stat(filepath.Join(repo, ".git")); err != nil {
		return ""
	}
	git := func(args ...string) (string, error) {
		cmd := exec.CommandContext(ctx, "git", args...)
		cmd.Dir = repo
		cmd.Env = append(installEnv(), "GIT_TERMINAL_PROMPT=0", "GCM_INTERACTIVE=never", "GIT_SSH_COMMAND=ssh -o BatchMode=yes")
		cmd.WaitDelay = time.Second
		out, err := cmd.Output()
		return strings.TrimSpace(string(out)), err
	}
	// Follow the same upstream as git pull. Never pull or build on startup.
	if _, err := git("rev-parse", "--verify", "@{upstream}"); err != nil {
		return "Kyrex update check unavailable. Check ~/kyrex upstream"
	}
	if _, err := git("fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", "--no-auto-maintenance"); err != nil {
		return "Kyrex update check unavailable"
	}
	count, err := git("rev-list", "--count", "HEAD..@{upstream}")
	if err != nil {
		return "Kyrex update check unavailable"
	}
	if n, err := strconv.Atoi(count); err == nil && n > 0 {
		if n == 1 {
			return "Kyrex is 1 commit behind. Run kx --update"
		}
		return fmt.Sprintf("Kyrex is %d commits behind. Run kx --update", n)
	}
	// A manual pull can leave the executable behind even on an up-to-date checkout.
	if revision != "" {
		head, err := git("rev-parse", "HEAD")
		if err == nil && revision != head {
			if _, err := git("merge-base", "--is-ancestor", revision, "HEAD"); err == nil {
				return "Kyrex binary is behind. Run kx --update"
			}
		}
	}
	return ""
}

func runUpdate() error {
	home, err := os.UserHomeDir()
	if err != nil {
		return fmt.Errorf("Kyrex update failed to locate home: %w", err)
	}
	repo := filepath.Join(home, "kyrex")
	outBin := filepath.Join(home, ".local", "bin", "kx")
	failure := updateFailurePath(home)
	fail := func(stage string, cause error) error {
		err := os.MkdirAll(filepath.Dir(failure), 0700)
		if err == nil {
			err = os.WriteFile(failure, []byte(stage), 0600)
		}
		if err != nil {
			fmt.Fprintf(os.Stderr, "Could not save update notice: %v\n", err)
		}
		return fmt.Errorf("Kyrex update failed at %s: %w. Fix the error above and retry kx --update", stage, cause)
	}
	if _, err := os.Stat(filepath.Join(repo, ".git")); err != nil {
		return fail("setup", fmt.Errorf("expected Kyrex checkout at %s", repo))
	}
	if err := os.MkdirAll(filepath.Dir(outBin), 0755); err != nil {
		return fail("setup", err)
	}
	steps := []struct {
		name string
		args []string
	}{
		{"git pull", []string{"git", "pull", "--ff-only"}},
		{"pip install", []string{"pip", "install", "-e", "kyrex_engine/", "--break-system-packages", "--quiet"}},
		{"go build", []string{"go", "build", "-o", outBin, "."}},
	}
	for _, step := range steps {
		fmt.Println("Kyrex update • " + step.name)
		cmd := exec.Command(step.args[0], step.args[1:]...)
		cmd.Dir, cmd.Stdout, cmd.Stderr = repo, os.Stdout, os.Stderr
		cmd.Env = installEnv()
		if err := cmd.Run(); err != nil {
			if step.name == "git pull" {
				fmt.Fprintln(os.Stderr, "Check local changes with git -C ~/kyrex status --short --branch")
			}
			return fail(step.name, err)
		}
	}
	if err := os.Remove(failure); err != nil && !errors.Is(err, os.ErrNotExist) {
		return fmt.Errorf("Kyrex updated but failed to clear %s: %w", failure, err)
	}
	fmt.Printf("Kyrex updated successfully. New binary: %s\n", outBin)
	return nil
}
