package tui

import (
	"strings"
	"testing"

	tea "github.com/charmbracelet/bubbletea"
)

func TestUpdateNoticeRendersWithoutChangingChat(t *testing.T) {
	m := NewModel(func(interface{}) error { return nil })
	updated, _ := m.Update(tea.WindowSizeMsg{Width: 100, Height: 40})
	m = updated.(Model)
	const notice = "Last update failed at git pull. Retry kx --update"
	updated, _ = m.Update(updateNoticeMsg(notice))
	m = updated.(Model)
	if !strings.Contains(m.View(), notice) {
		t.Fatal("missing startup notice")
	}
	m.HasSentFirstMessage = true
	m.MouseEnabled = true
	if !strings.Contains(m.View(), notice) {
		t.Fatal("missing active chat notice")
	}
	if strings.Contains(strings.Join(m.History, "\n"), notice) {
		t.Fatal("notice added to chat")
	}
}
