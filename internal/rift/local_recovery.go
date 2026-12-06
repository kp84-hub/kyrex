package rift

import (
	"io/fs"
	"maps"
	"os"
	"path/filepath"
)

type localEntry struct {
	mode    fs.FileMode
	content string // file digest or symlink target
}

type localSnapshot struct {
	entries map[string]localEntry
	err     error
}

// HasLocalBaseline reports whether this workspace uses filesystem recovery.
func (ws *Workspace) HasLocalBaseline() bool {
	return ws.localBaseline != nil
}

func (m *Manager) snapshotLocal(root string) localSnapshot {
	entries := make(map[string]localEntry)
	ignore := m.ignore()
	err := filepath.WalkDir(root, func(path string, entry fs.DirEntry, err error) error {
		if err != nil || path == root {
			return err
		}
		rel, err := filepath.Rel(root, path)
		if err != nil {
			return err
		}
		if ignore.Match(rel, entry.IsDir()) || isMergeIgnored(filepath.ToSlash(rel)) ||
			entry.Name() == PersistentMarker || entry.Name() == ".git" {
			if entry.IsDir() {
				return fs.SkipDir
			}
			return nil
		}
		info, err := entry.Info()
		if err != nil {
			return err
		}
		record := localEntry{mode: info.Mode()}
		switch {
		case record.mode.IsRegular():
			record.content, err = fileSum(path)
		case record.mode&fs.ModeSymlink != 0:
			record.content, err = os.Readlink(path)
		}
		if err != nil {
			return err
		}
		entries[rel] = record
		return nil
	})
	return localSnapshot{entries: entries, err: err}
}

// NeedsRecovery checks whether the clone contains changes that are absent from
// the source. An unreliable check also retains the clone.
func (m *Manager) NeedsRecovery(ws *Workspace) (bool, error) {
	if !ws.HasLocalBaseline() {
		pending, err := m.UnmergedChanges(ws)
		return len(pending) > 0, err
	}
	baseline := ws.localBaseline
	if baseline.err != nil {
		return false, baseline.err
	}
	current := m.snapshotLocal(ws.Root)
	if current.err != nil {
		return false, current.err
	}
	if maps.Equal(baseline.entries, current.entries) {
		return false, nil
	}

	source := m.snapshotLocal(ws.Source)
	if source.err != nil {
		return false, source.err
	}
	for path, entry := range current.entries {
		if baseline.entries[path] != entry && source.entries[path] != entry {
			return true, nil
		}
	}
	for path := range baseline.entries {
		_, stillInClone := current.entries[path]
		_, stillInSource := source.entries[path]
		if !stillInClone && stillInSource {
			return true, nil
		}
	}
	return false, nil
}
