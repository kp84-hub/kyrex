package tui

import (
	"strings"
	"testing"
	"time"

	tea "github.com/charmbracelet/bubbletea"
)

func inputTestModel() (Model, *[]interface{}) {
	calls := make([]interface{}, 0, 1)
	m := NewModel(func(v interface{}) error {
		calls = append(calls, v)
		return nil
	})
	return m, &calls
}

func assertQuitCommand(t *testing.T, cmd tea.Cmd) {
	t.Helper()
	if cmd == nil {
		t.Fatal("expected quit command, got nil")
	}
	if _, ok := cmd().(tea.QuitMsg); !ok {
		t.Fatalf("expected tea.QuitMsg, got %T", cmd())
	}
}

func TestPhysicalEnterSubmits(t *testing.T) {
	m, calls := inputTestModel()
	nm, _ := m.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("normal prompt")})
	m = nm.(Model)
	nm, _ = m.Update(tea.KeyMsg{Type: tea.KeyEnter})
	m = nm.(Model)

	if len(*calls) != 1 {
		t.Fatalf("expected one submitted message, got %d", len(*calls))
	}
	if len(m.History) == 0 || m.Textarea.Value() != "" {
		t.Fatalf("Enter did not submit and reset textarea: history=%q textarea=%q", m.History, m.Textarea.Value())
	}
}

func TestFastPhysicalEnterSubmits(t *testing.T) {
	m, calls := inputTestModel()
	nm, _ := m.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("fast prompt")})
	m = nm.(Model)
	m._lastKeyTime = time.Now()
	nm, _ = m.Update(tea.KeyMsg{Type: tea.KeyEnter})
	m = nm.(Model)

	if len(*calls) != 1 || len(m.History) == 0 {
		t.Fatalf("fast Enter was not submitted: calls=%d history=%q", len(*calls), m.History)
	}
}

func TestCtrlCQuitsFromNormalChat(t *testing.T) {
	m := NewModel(nil)
	_, cmd, handled := m.handleKeyMsg(tea.KeyMsg{Type: tea.KeyCtrlC}, time.Time{})
	if !handled {
		t.Fatal("Ctrl+C was not handled")
	}
	assertQuitCommand(t, cmd)
}

func TestCtrlCQuitsFromActiveModalStates(t *testing.T) {
	cases := []struct {
		name string
		set  func(*Model)
	}{
		{"usage overlay", func(m *Model) { m._usageOverlayActive = true }},
		{"setup", func(m *Model) { m._setupActive = true; m._setupStep = 0 }},
		{"model picker", func(m *Model) { m._modelPickerActive = true }},
		{"mcp picker", func(m *Model) { m._mcpPickerActive = true }},
		{"race picker", func(m *Model) { m._raceModelPickerActive = true }},
		{"consult picker", func(m *Model) { m._consultModelPickerActive = true }},
		{"command picker", func(m *Model) { m._cmdPickerActive = true }},
		{"confirmation", func(m *Model) { m.ConfirmID = "confirm" }},
		{"sweep", func(m *Model) { m.SweepActive = true }},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			m := NewModel(nil)
			tc.set(&m)
			_, cmd, handled := m.handleKeyMsg(tea.KeyMsg{Type: tea.KeyCtrlC}, time.Time{})
			if !handled {
				t.Fatal("Ctrl+C was not handled")
			}
			assertQuitCommand(t, cmd)
		})
	}
}

func TestBracketedPasteThenSeparateEnterSubmits(t *testing.T) {
	m, calls := inputTestModel()
	paste := "please fix this large pasted prompt"
	nm, _ := m.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune(paste), Paste: true})
	m = nm.(Model)
	nm, _ = m.Update(tea.KeyMsg{Type: tea.KeyEnter})
	m = nm.(Model)

	if len(*calls) != 1 {
		t.Fatalf("separate Enter after paste did not submit: calls=%d", len(*calls))
	}
	if len(m.History) == 0 || len(m._composerPastes) != 0 {
		t.Fatalf("paste buffer was not submitted and cleared: history=%q pastes=%v", m.History, m._composerPastes)
	}
}

func TestPastedNewlineAndCRLFRemainContent(t *testing.T) {
	for _, tc := range []struct {
		name string
		text string
		want string
	}{
		{"newline", "paste line one\npaste line two with enough text", "paste line one\npaste line two with enough text"},
		{"crlf", "paste line one\r\npaste line two with enough text", "paste line one\npaste line two with enough text"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			m, calls := inputTestModel()
			nm, _ := m.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune(tc.text), Paste: true})
			m = nm.(Model)
			nm, _ = m.Update(tea.KeyMsg{Type: tea.KeyEnter})
			m = nm.(Model)
			if len(*calls) != 1 {
				t.Fatalf("paste was not submitted: calls=%d", len(*calls))
			}
			payload, ok := (*calls)[0].(map[string]string)
			if !ok || payload["content"] != tc.want {
				t.Fatalf("submitted content = %#v, want %q", (*calls)[0], tc.want)
			}
		})
	}
}

func TestPhysicalEnterIsDistinctFromPastedNewline(t *testing.T) {
	m, calls := inputTestModel()
	text := "content before newline\ncontent after newline"
	nm, _ := m.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune(text), Paste: true})
	m = nm.(Model)
	nm, _ = m.Update(tea.KeyMsg{Type: tea.KeyEnter})
	m = nm.(Model)

	if len(*calls) != 1 {
		t.Fatalf("physical Enter did not submit separately from pasted newline: calls=%d", len(*calls))
	}
	payload := (*calls)[0].(map[string]string)
	if payload["content"] != text {
		t.Fatalf("physical Enter changed pasted newline content: got %#v", payload["content"])
	}
}

func TestPlainInputPreservesLongChunksAndSpacesInOrder(t *testing.T) {
	m, calls := inputTestModel()
	first := "uninterrupted-long-input-chunk"
	last := "another-uninterrupted-long-input-chunk"
	spaces := strings.Repeat(" ", 100)
	m = composerKey(m, tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune(first)})
	for range spaces {
		m = composerKey(m, tea.KeyMsg{Type: tea.KeySpace, Runes: []rune{' '}})
	}
	m = composerKey(m, tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune(last)})
	m = composerKey(m, tea.KeyMsg{Type: tea.KeyEnter})
	assertComposerSubmission(t, *calls, first+spaces+last)
}

func TestBracketedPastesPreserveWhitespaceAtTheirInsertionPoints(t *testing.T) {
	m, calls := inputTestModel()
	code := strings.Repeat(" ", 100) + "while ready:\r\n\twork()\r\n  "
	short := "\tlast\n"

	m = composerKey(m, tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("after")})
	m = composerKey(m, tea.KeyMsg{Type: tea.KeyHome})
	m = composerKey(m, tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune(code), Paste: true})
	m = composerKey(m, tea.KeyMsg{Type: tea.KeyEnd})
	m = composerKey(m, tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune(short), Paste: true})
	if len(*calls) != 0 {
		t.Fatal("pasting submitted the prompt")
	}
	m = composerKey(m, tea.KeyMsg{Type: tea.KeyEnter})
	assertComposerSubmission(t, *calls, normalizeComposerText(code)+"after"+short)
	if got := m.composerText(); got != "" {
		t.Fatalf("draft after sending = %q; want empty", got)
	}
}

func TestManualPasteNewlinesWaitForExplicitSubmit(t *testing.T) {
	m, calls := inputTestModel()
	m = composerKey(m, tea.KeyMsg{Type: tea.KeyCtrlG})
	m = composerKey(m, tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("example")})
	m = composerKey(m, tea.KeyMsg{Type: tea.KeyEnter})
	m = composerKey(m, tea.KeyMsg{Type: tea.KeyCtrlJ})
	m = composerKey(m, tea.KeyMsg{Type: tea.KeyTab})
	m = composerKey(m, tea.KeyMsg{Type: tea.KeySpace})
	m = composerKey(m, tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("body")})
	m = composerKey(m, tea.KeyMsg{Type: tea.KeyEnter})
	m = composerKey(m, tea.KeyMsg{Type: tea.KeyCtrlG})
	if m._manualPasteActive || len(*calls) != 0 {
		t.Fatal("ending manual paste must return to the draft without sending")
	}
	if got := m.composerText(); got != "example\n\t body\n" {
		t.Fatalf("captured clipboard = %q", got)
	}
	m = composerKey(m, tea.KeyMsg{Type: tea.KeyEnter})
	assertComposerSubmission(t, *calls, "example\n\t body\n")
}

func composerKey(m Model, key tea.KeyMsg) Model {
	next, _ := m.Update(key)
	return next.(Model)
}

func assertComposerSubmission(t *testing.T, calls []interface{}, want string) {
	t.Helper()
	if len(calls) != 1 {
		t.Fatalf("expected one submission, got %d", len(calls))
	}
	payload, ok := calls[0].(map[string]string)
	if !ok || payload["type"] != "chat" || payload["content"] != want {
		t.Fatalf("submission = %#v, want chat with %q", calls[0], want)
	}
}

func TestCancelManualPasteKeepsExistingDraft(t *testing.T) {
	m, calls := inputTestModel()
	for _, key := range []tea.KeyMsg{
		{Type: tea.KeyRunes, Runes: []rune("original draft")},
		{Type: tea.KeyCtrlG},
		{Type: tea.KeyRunes, Runes: []rune("discard this")},
		{Type: tea.KeyEsc},
		{Type: tea.KeyEnter},
	} {
		m = composerKey(m, key)
	}
	assertComposerSubmission(t, *calls, "original draft")
}
