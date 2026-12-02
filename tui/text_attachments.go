package tui

import (
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"
)

const textAttachmentLimit = 128 * 1024

type textAttachment struct {
	Name string `json:"name"`
	Text string `json:"text"`
}

func readTextAttachment(path string, remaining int) (textAttachment, error) {
	info, err := os.Stat(path)
	if err != nil {
		return textAttachment{}, err
	}
	if !info.Mode().IsRegular() {
		return textAttachment{}, fmt.Errorf("choose a regular text file")
	}
	if info.Size() > int64(remaining) {
		return textAttachment{}, fmt.Errorf("text attachments can total up to 128 KiB")
	}
	file, err := os.Open(path)
	if err != nil {
		return textAttachment{}, err
	}
	defer file.Close()

	data, err := io.ReadAll(io.LimitReader(file, int64(remaining)+1))
	if err != nil {
		return textAttachment{}, err
	}
	if len(data) > remaining {
		return textAttachment{}, fmt.Errorf("text attachments can total up to 128 KiB")
	}
	if len(data) == 0 {
		return textAttachment{}, fmt.Errorf("the file is empty")
	}
	text := string(data)
	if !utf8.ValidString(text) || strings.ContainsRune(text, 0) {
		return textAttachment{}, fmt.Errorf("choose a UTF-8 text file")
	}
	return textAttachment{Name: filepath.Base(path), Text: text}, nil
}

// Resolve paths in the terminal's source project. The engine's isolated copy
// may have been made before a file was transferred to the host.
func (m Model) attachmentPath(argument string) (string, error) {
	path := strings.TrimSpace(argument)
	if len(path) >= 2 && (path[0] == '"' || path[0] == '\'') && path[len(path)-1] == path[0] {
		path = path[1 : len(path)-1]
	}
	if path == "" {
		return "", fmt.Errorf("enter a file path after /attach")
	}
	if strings.HasPrefix(path, "~/") {
		home, err := os.UserHomeDir()
		if err != nil {
			return "", err
		}
		return filepath.Join(home, path[2:]), nil
	}
	if !filepath.IsAbs(path) && m.Workspace != nil && m.Workspace.Source != "" {
		return filepath.Join(m.Workspace.Source, path), nil
	}
	return filepath.Abs(path)
}

func attachmentLabel(name string) string {
	return strings.Map(func(r rune) rune {
		if unicode.IsControl(r) {
			return '?'
		}
		return r
	}, name)
}

func (m Model) attachmentNames() string {
	names := make([]string, 0, len(m._textAttachments))
	for _, file := range m._textAttachments {
		names = append(names, attachmentLabel(file.Name))
	}
	return strings.Join(names, ", ")
}

func (m Model) attachmentStatus() string {
	switch n := len(m._textAttachments); n {
	case 0:
		return ""
	case 1:
		return "1 file attached"
	default:
		return fmt.Sprintf("%d files attached", n)
	}
}

func (m *Model) attachmentNotice(text string) {
	m.Toast = attachmentLabel(text)
	m.ToastEnd = time.Now().Add(5 * time.Second)
}

func (m *Model) handleAttachments(input string) bool {
	command, argument, _ := strings.Cut(input, " ")
	switch command {
	case "/attach":
		if strings.TrimSpace(argument) == "" {
			if len(m._textAttachments) == 0 {
				m.attachmentNotice("Use /attach <file path> to add a text file to your next message")
			} else {
				m.attachmentNotice("Attached: " + m.attachmentNames())
			}
			break
		}
		path, err := m.attachmentPath(argument)
		if err == nil {
			remaining := textAttachmentLimit
			for _, file := range m._textAttachments {
				remaining -= len(file.Text)
			}
			var file textAttachment
			file, err = readTextAttachment(path, remaining)
			if err == nil {
				m._textAttachments = append(m._textAttachments, file)
				m.attachmentNotice("Attached for the next message: " + file.Name)
			}
		}
		if err != nil {
			m.attachmentNotice("Could not attach file: " + err.Error())
		}
	case "/detach":
		if argument != "" {
			m.attachmentNotice("Use /detach to remove all pending attachments")
		} else {
			m._textAttachments = nil
			m.attachmentNotice("Attachments cleared")
		}
	default:
		return false
	}
	m.Textarea.Reset()
	m.applyLayout(m.recalculateLayout())
	return true
}

func (m Model) promptWithTextAttachments(prompt string) string {
	// Keep file text in the ordinary user message, clearly delimited as data.
	// A file cannot introduce a system message, tool call, or terminal command.
	files, _ := json.Marshal(m._textAttachments)
	return "User message:\n" + prompt + "\n\nAttached text files (JSON reference data):\n" + string(files)
}
