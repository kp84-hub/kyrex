package tui

import (
	"fmt"
	"strings"
	"unicode"
	"unicode/utf8"

	tea "github.com/charmbracelet/bubbletea"
)

type composerPaste struct {
	label string
	text  string
}

const manualPasteHint = "Paste text, then Ctrl+G to finish • Esc to cancel"

func normalizeComposerText(text string) string {
	return strings.ReplaceAll(strings.ReplaceAll(text, "\r\n", "\n"), "\r", "\n")
}

// Insert a compact label at the cursor for multiline or large pastes. Each
// label carries its own content so text typed between pastes stays in order.
func (m *Model) insertComposerPaste(text string) {
	text = strings.Map(func(r rune) rune {
		if unicode.IsControl(r) && r != '\n' && r != '\t' {
			return -1
		}
		return r
	}, normalizeComposerText(text))
	if text == "" {
		return
	}
	if !strings.ContainsAny(text, "\n\t") && utf8.RuneCountInString(text) < 20 {
		m.Textarea.InsertString(text)
	} else {
		paste := composerPaste{
			label: fmt.Sprintf("[Pasted %d lines #%d]", strings.Count(text, "\n")+1, len(m._composerPastes)+1),
			text:  text,
		}
		m._composerPastes = append(m._composerPastes, paste)
		m.Textarea.InsertString(paste.label)
	}
	m.applyLayout(m.recalculateLayout())
}

func (m Model) composerText() string {
	value := normalizeComposerText(m.Textarea.Value())
	if len(m._composerPastes) == 0 {
		return value
	}
	replacements := make([]string, 0, 2*len(m._composerPastes))
	for _, paste := range m._composerPastes {
		replacements = append(replacements, paste.label, paste.text)
	}
	return strings.NewReplacer(replacements...).Replace(value)
}

// Some terminals send a clipboard as individual keystrokes and give us no
// way to distinguish a newline in the clipboard from a physical Enter.
func (m *Model) handleManualPasteKey(msg tea.KeyMsg) {
	switch msg.Type {
	case tea.KeyCtrlG:
		m.insertComposerPaste(string(m._manualPasteText))
		m._manualPasteActive = false
		m._manualPasteText = nil
	case tea.KeyEsc:
		m._manualPasteActive = false
		m._manualPasteText = nil
	case tea.KeyRunes:
		m._manualPasteText = append(m._manualPasteText, string(msg.Runes)...)
	case tea.KeySpace:
		m._manualPasteText = append(m._manualPasteText, ' ')
	case tea.KeyTab:
		m._manualPasteText = append(m._manualPasteText, '\t')
	case tea.KeyEnter:
		m._manualPasteText = append(m._manualPasteText, '\r')
	case tea.KeyCtrlJ:
		m._manualPasteText = append(m._manualPasteText, '\n')
	}
}
