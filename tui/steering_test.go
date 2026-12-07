package tui

import (
	"strings"
	"testing"

	tea "github.com/charmbracelet/bubbletea"
)

func TestPasteAndSteerDuringActiveTurn(t *testing.T) {
	m, calls := inputTestModel()
	m = submitAttachmentDraft(m, "Inspect the reply path.")
	m = applyEvents(m, MsgFromEngine{Type: "token", Content: "I found the provider."})
	if m.IsThinking {
		t.Fatal("fixture must exercise steering outside the reasoning phase")
	}

	prompt := "Keep Gemini.\n  Use its existing stream."
	updated, _ := m.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune(prompt), Paste: true})
	m = updated.(Model)
	if len(*calls) != 1 {
		t.Fatal("pasting should leave a draft until Enter")
	}
	updated, _ = m.Update(tea.KeyMsg{Type: tea.KeyEnter})
	m = updated.(Model)
	if len(*calls) != 2 {
		t.Fatalf("expected one additional request, got %#v", *calls)
	}
	request, ok := (*calls)[1].(map[string]string)
	if !ok || request["type"] != "steer" || request["content"] != prompt {
		t.Fatalf("steering request changed in transit: %#v", *calls)
	}
	if m.CurrToken != "I found the provider." || m.composerText() != "" {
		t.Fatal("submitting should clear the draft while preserving live output")
	}
	m = applyEvents(m,
		MsgFromEngine{Type: "chat_done", Outcome: "redirected"},
		MsgFromEngine{Type: "phase", Value: "IDLE"},
		MsgFromEngine{Type: "steer_started", Content: prompt},
		MsgFromEngine{Type: "token", Content: "I'll reuse the existing stream."},
	)
	if m._pendingSteers != 0 || !m._turnInFlight || m.CurrToken != "I'll reuse the existing stream." {
		t.Fatal("steering should reopen the turn and accept its output")
	}
	if !strings.Contains(strings.Join(m.History, "\n"), "> "+prompt) {
		t.Fatalf("the submitted instruction is missing from history: %#v", m.History)
	}
}

func TestEscapeInterruptsAfterFirstToken(t *testing.T) {
	m, calls := inputTestModel()
	m = submitAttachmentDraft(m, "Inspect the reply path.")
	m = applyEvents(m, MsgFromEngine{Type: "token", Content: "Checking the provider."})
	updated, _ := m.Update(tea.KeyMsg{Type: tea.KeyEsc})
	m = updated.(Model)
	if !m._interruptPending || len(*calls) != 2 {
		t.Fatal("Esc should interrupt the active turn after it starts streaming")
	}
	request, ok := (*calls)[1].(map[string]interface{})
	if !ok || request["type"] != "interrupt" {
		t.Fatalf("expected an interrupt, got %#v", (*calls)[1])
	}
}
