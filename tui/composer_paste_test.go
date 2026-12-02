package tui

import (
	"io"
	"strings"
	"testing"
	"time"

	tea "github.com/charmbracelet/bubbletea"
)

func TestTerminalBracketedPasteAcrossInputReads(t *testing.T) {
	reader, writer := io.Pipe()
	defer reader.Close()
	defer writer.Close()

	sent := make(chan interface{}, 1)
	model := NewModel(func(payload interface{}) error {
		sent <- payload
		return nil
	})
	program := tea.NewProgram(model, tea.WithInput(reader), tea.WithOutput(io.Discard),
		tea.WithoutRenderer(), tea.WithoutSignalHandler())
	done := make(chan error, 1)
	go func() {
		_, err := program.Run()
		done <- err
	}()
	defer program.Quit()

	line := strings.Repeat(" ", 100) + "\tprint('NeeDoh')"
	content := strings.Repeat(line+"\r\n", 64)
	for _, chunk := range []string{"\x1b[200~", content, "\x1b[20", "1~", "\r"} {
		if _, err := io.WriteString(writer, chunk); err != nil {
			t.Fatal(err)
		}
	}
	select {
	case submission := <-sent:
		assertComposerSubmission(t, []interface{}{submission}, strings.Repeat(line+"\n", 64))
	case err := <-done:
		t.Fatalf("TUI quit before submit: %v", err)
	case <-time.After(3 * time.Second):
		t.Fatal("TUI did not submit after Enter")
	}
}
