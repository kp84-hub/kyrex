package tui

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	tea "github.com/charmbracelet/bubbletea"
	"github.com/kp84-hub/kx/internal/rift"
)

func TestTextAttachmentsReachOnlyTheNextChatMessage(t *testing.T) {
	project := t.TempDir()
	name, contents := "notes for Kyrex.txt", "  Example:\r\n\tkeep all whitespace\r\n"
	path := filepath.Join(project, name)
	if err := os.WriteFile(path, []byte(contents), 0600); err != nil {
		t.Fatal(err)
	}
	other := filepath.Join(t.TempDir(), "prompt.md")
	if err := os.WriteFile(other, []byte("# Extra"), 0600); err != nil {
		t.Fatal(err)
	}

	m, calls := inputTestModel()
	m.Workspace = &rift.Workspace{Source: project, Root: t.TempDir()}
	resized, _ := m.Update(tea.WindowSizeMsg{Width: 70, Height: 38})
	m = resized.(Model)
	m = submitAttachmentDraft(m, `/attach "notes for Kyrex.txt"`)
	m = submitAttachmentDraft(m, "/attach "+other)
	if len(*calls) != 0 || m.attachmentStatus() != "2 files attached" {
		t.Fatalf("attachments should stay in the draft: %v, %s", *calls, m.attachmentStatus())
	}
	if !strings.Contains(m.View(), "2 files attached") {
		t.Fatal("queued files should be visible on the startup screen")
	}
	if err := os.WriteFile(path, []byte("changed after attach"), 0600); err != nil {
		t.Fatal(err)
	}

	m = submitAttachmentDraft(m, "Review these notes.")
	if len(*calls) != 1 {
		t.Fatalf("expected one message, got %d", len(*calls))
	}
	payload := (*calls)[0].(map[string]string)
	lead, body, found := strings.Cut(payload["content"], "\n\nAttached text files (JSON reference data):\n")
	if payload["type"] != "chat" || lead != "User message:\nReview these notes." || !found {
		t.Fatalf("unexpected upload message: %#v", payload)
	}
	var files []textAttachment
	if err := json.Unmarshal([]byte(body), &files); err != nil {
		t.Fatal(err)
	}
	if len(files) != 2 || files[0] != (textAttachment{Name: name, Text: contents}) ||
		files[1] != (textAttachment{Name: "prompt.md", Text: "# Extra"}) {
		t.Fatalf("attachments changed in transit: %#v", files)
	}
	if got := strings.Join(m.History, "\n"); strings.Contains(got, "keep all whitespace") || !strings.Contains(got, name) {
		t.Fatalf("the transcript should show attachment names: %q", got)
	}
	if len(m._textAttachments) != 0 {
		t.Fatal("attachments should leave the draft after sending")
	}
	m = applyEvents(m, MsgFromEngine{Type: "chat_done"})
	_ = submitAttachmentDraft(m, "Next message.")
	assertComposerSubmission(t, (*calls)[1:], "Next message.")
}

func TestTextAttachmentQueueValidationAndDetach(t *testing.T) {
	m, calls := inputTestModel()
	dir := t.TempDir()
	m.Workspace = &rift.Workspace{Source: dir}
	for name, content := range map[string]string{
		"binary.txt":   "\x00\xff",
		"too-big.txt":  strings.Repeat("x", textAttachmentLimit+1),
		"accepted.txt": strings.Repeat("x", textAttachmentLimit-1),
		"other.txt":    "extra",
	} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(content), 0600); err != nil {
			t.Fatal(err)
		}
	}
	for _, name := range []string{".", "binary.txt", "too-big.txt", "missing.txt"} {
		m = submitAttachmentDraft(m, "/attach "+name)
		if len(m._textAttachments) != 0 || !strings.Contains(m.Toast, "Could not attach") {
			t.Fatalf("invalid attachment %q was not rejected visibly", name)
		}
	}
	m = submitAttachmentDraft(m, "/attach accepted.txt")
	m = submitAttachmentDraft(m, "/attach other.txt")
	if len(m._textAttachments) != 1 || !strings.Contains(m.Toast, "128 KiB") {
		t.Fatal("expected a visible aggregate size limit error")
	}
	m = submitAttachmentDraft(m, "/attach")
	if !strings.Contains(m.Toast, "accepted.txt") {
		t.Fatal("queued filename missing from the listing")
	}
	m = submitAttachmentDraft(m, "/detach")
	if len(m._textAttachments) != 0 || len(*calls) != 0 {
		t.Fatal("detach should clear the draft without sending anything")
	}
}

func TestTextAttachmentDraftSurvivesSendError(t *testing.T) {
	m := NewModel(func(interface{}) error { return errors.New("pipe closed") })
	m._textAttachments = []textAttachment{{Name: "notes.txt", Text: "file content"}}

	m = submitAttachmentDraft(m, "   First line\n\tSecond line")
	if got := m.composerText(); got != "   First line\n\tSecond line" {
		t.Fatalf("draft lost after send error: %q", got)
	}
	if len(m._textAttachments) != 1 || len(m.History) != 0 || !strings.Contains(m.Toast, "Could not send") {
		t.Fatal("failed send should keep the attachments queued without recording a sent message")
	}
}

func submitAttachmentDraft(m Model, text string) Model {
	m = composerKey(m, tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune(text), Paste: true})
	return composerKey(m, tea.KeyMsg{Type: tea.KeyEnter})
}
