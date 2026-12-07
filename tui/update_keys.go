package tui

import (
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"github.com/atotto/clipboard"
	tea "github.com/charmbracelet/bubbletea"
	"github.com/kp84-hub/kx/internal/race"
	"github.com/kp84-hub/kx/tui/components"
)

// isSGRMouseFragment reports whether s is (part of) an SGR 1006 mouse
// report such as ESC[<65;14;44M or ESC[<65;14;44m.
//
// Bubble Tea can tear a single report into arbitrary KeyRunes chunks
// (ESC, "[<65;14;44", "M", ...), and can even deliver concatenated or
// ESC-less fragments. A string is treated as mouse data only when, after
// removing ESC bytes and optional trailing M/m terminators, it carries the
// CSI mouse marker "[<" and contains nothing but mouse-report characters
// (digits, ';', '[', '<', 'M', 'm'). Ordinary text -- letters, spaces,
// punctuation such as "a[<b", or digit/semicolon runs like "1;2" without
// the marker -- is never classified as a fragment and is preserved.
func isSGRMouseFragment(s string) bool {
	s = strings.ReplaceAll(s, "\x1b", "")
	s = strings.TrimSuffix(s, "M")
	s = strings.TrimSuffix(s, "m")
	if !strings.Contains(s, "[<") {
		return false
	}
	if s == "" {
		return false
	}
	for _, r := range s {
		switch {
		case r >= '0' && r <= '9':
		case r == ';' || r == '[' || r == '<' || r == 'M' || r == 'm':
		default:
			return false
		}
	}
	return true
}

// availableCommands is the full set of slash commands shown by the command picker.
var availableCommands = []string{
	"/new", "/branch", "/checkout", "/tree", "/undo", "/bookmark",
	"/export", "/skill", "/spawn", "/mcp", "/mcp-browse", "/model", "/help", "/setup", "/autoapprove", "/race", "/consult",
	"/quiet", "/verbose", "/attach", "/detach",
}

// filterCommands returns commands that start with the given input (case-insensitive).
func filterCommands(input string) []string {
	input = strings.ToLower(input)
	var filtered []string
	for _, cmd := range availableCommands {
		if strings.HasPrefix(strings.ToLower(cmd[1:]), input) {
			filtered = append(filtered, cmd)
		}
	}
	return filtered
}

// activateCommandPicker opens the slash-command picker with the given filter text.
func (m *Model) activateCommandPicker(input string) {
	m._cmdPickerActive = true
	m._cmdPickerInput = input
	m._cmdPickerItems = filterCommands(input)
	m._cmdPickerIndex = 0
	value := "/" + input
	m.Textarea.SetValue(value)
	m.Textarea.SetCursor(len([]rune(value)))
}

// closeCommandPicker hides the slash-command picker without changing the textarea.
func (m *Model) closeCommandPicker() {
	m._cmdPickerActive = false
	m._cmdPickerItems = nil
	m._cmdPickerIndex = 0
	m._cmdPickerInput = ""
}

// selectCommandPickerItem fills the highlighted command into the textarea.
func (m *Model) selectCommandPickerItem() {
	if m._cmdPickerIndex >= 0 && m._cmdPickerIndex < len(m._cmdPickerItems) {
		value := m._cmdPickerItems[m._cmdPickerIndex] + " "
		m.Textarea.SetValue(value)
		m.Textarea.SetCursor(len([]rune(value)))
		m.closeCommandPicker()
	}
}

// handleCommandPickerKey handles keyboard input while the command picker is open.
func (m Model) handleCommandPickerKey(msg tea.KeyMsg) (Model, tea.Cmd, bool) {
	switch msg.Type {
	case tea.KeyEnter, tea.KeyTab:
		m.selectCommandPickerItem()
		return m, nil, true
	case tea.KeyUp:
		if m._cmdPickerIndex > 0 {
			m._cmdPickerIndex--
		}
		return m, nil, true
	case tea.KeyDown:
		if m._cmdPickerIndex < len(m._cmdPickerItems)-1 {
			m._cmdPickerIndex++
		}
		return m, nil, true
	case tea.KeyEsc:
		m.closeCommandPicker()
		m.Textarea.SetValue("")
		m.Textarea.SetCursor(0)
		return m, nil, true
	case tea.KeyBackspace:
		if len(m._cmdPickerInput) > 0 {
			m._cmdPickerInput = m._cmdPickerInput[:len(m._cmdPickerInput)-1]
			m._cmdPickerItems = filterCommands(m._cmdPickerInput)
			m._cmdPickerIndex = 0
			value := "/" + m._cmdPickerInput
			m.Textarea.SetValue(value)
			m.Textarea.SetCursor(len([]rune(value)))
		} else {
			m.closeCommandPicker()
			m.Textarea.SetValue("")
			m.Textarea.SetCursor(0)
		}
		return m, nil, true
	case tea.KeyRunes:
		s := string(msg.Runes)
		if s == " " || s == "\r" || s == "\n" {
			input := m._cmdPickerInput
			m.closeCommandPicker()
			value := "/" + input + " "
			m.Textarea.SetValue(value)
			m.Textarea.SetCursor(len([]rune(value)))
			return m, nil, true
		}
		m._cmdPickerInput += s
		m._cmdPickerItems = filterCommands(m._cmdPickerInput)
		m._cmdPickerIndex = 0
		value := "/" + m._cmdPickerInput
		m.Textarea.SetValue(value)
		m.Textarea.SetCursor(len([]rune(value)))
		return m, nil, true
	default:
		// Close picker for other keys and let the textarea handle them.
		m.closeCommandPicker()
		return m, nil, false
	}
}

// handleKeyMsg processes all keyboard input.
// Returns (model, cmd, handled) where handled=true means the caller should return immediately.
func (m Model) handleKeyMsg(msg tea.KeyMsg, prevKeyTime time.Time) (Model, tea.Cmd, bool) {
	// Ctrl+C is a global exit and must not be consumed by an active modal,
	// picker, confirmation gate, or the textarea.
	if msg.Type == tea.KeyCtrlC {
		if m._metrics != nil {
			m._metrics.WriteReport("/tmp/kyrex_render_metrics.txt")
		}
		return m, tea.Quit, true
	}

	if m._manualPasteActive {
		m.handleManualPasteKey(msg)
		return m, nil, true
	}

	// Strip mouse tracking escape codes that may leak through as KeyMsg events.
	// Bubble Tea can tear an SGR 1006 report (ESC[<b;x;yM) into arbitrary
	// fragments, so any run that looks like mouse data -- complete or partial,
	// concatenated or ESC-less -- is dropped before it reaches the composer.
	if !msg.Paste && msg.Type == tea.KeyRunes && len(msg.Runes) > 0 {
		if isSGRMouseFragment(string(msg.Runes)) {
			return m, nil, true
		}
	}

	// --- USAGE OVERLAY: intercept keys ---
	if m._usageOverlayActive {
		if msg.String() == "esc" || msg.String() == "q" {
			m._usageOverlayActive = false
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			return m, nil, true
		}
		return m, nil, true
	}

	// --- SETUP FLOW: intercept keys ---
	if m._setupActive {
		return m.handleSetupKey(msg)
	}

	// --- MODEL PICKER: intercept keys ---
	if m._modelPickerActive {
		return m.handleModelPickerKey(msg)
	}

	// --- MCP CONNECTOR PICKER: intercept keys ---
	if m._mcpPickerActive {
		return m.handleMCPPickerKey(msg)
	}

	// --- RACE MODEL PICKER: intercept keys ---
	if m._raceModelPickerActive {
		return m.handleRaceModelPickerKey(msg)
	}

	// --- CONSULT MODEL PICKER: intercept keys ---
	if m._consultModelPickerActive {
		return m.handleConsultModelPickerKey(msg)
	}

	// --- COMMAND PICKER: intercept keys while open or activate on "/" ---
	if m._cmdPickerActive && !msg.Paste && msg.Type != tea.KeyCtrlG {
		return m.handleCommandPickerKey(msg)
	}
	if !msg.Paste && msg.Type == tea.KeyRunes && len(msg.Runes) > 0 {
		value := m.Textarea.Value()
		s := string(msg.Runes)
		if value == "" && s == "/" {
			m.activateCommandPicker("")
			return m, nil, true
		}
		if value == "/" && s != " " {
			m.activateCommandPicker(s)
			return m, nil, true
		}
		// Pasting a complete slash command (e.g. "/clear") activates the picker.
		if value == "" && strings.HasPrefix(s, "/") && !strings.Contains(s, " ") {
			m.activateCommandPicker(s[1:])
			return m, nil, true
		}
	}

	// --- CONSULT CONFIRM: intercept y/n ---
	if m._consultConfirmPending {
		if msg.String() == "y" || msg.String() == "Y" {
			m._consultConfirmPending = false
			m._consultActive = true
			m.HasSentFirstMessage = true
			focus := m._consultConfirmFocus
			models := m._consultConfirmModels
			history := m.History
			srcDir := ""
			if m.Workspace != nil {
				srcDir = m.Workspace.Source
			}
			m._consultConfirmFocus = ""
			m._consultConfirmModels = nil
			m._consultTaskSent = make(map[int]bool)
			m.History = append(m.History, "Cloning helper lanes...")
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			m.Viewport.GotoBottom()
			return m, startConsultCmd(focus, models, history, srcDir, m.getProvider(), m.getBaseURL()), true
		}
		// Any other key cancels.
		m._consultConfirmPending = false
		m._consultConfirmFocus = ""
		m._consultConfirmModels = nil
		m._consultActive = false
		m.History = append(m.History, "Consult cancelled.")
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		m.Viewport.GotoBottom()
		return m, nil, true
	}

	// --- RACE CONFIRM: intercept y/n ---
	if m._raceConfirmPending {
		if msg.String() == "y" || msg.String() == "Y" {
			m._raceConfirmPending = false
			m.RaceMode = true
			m.HasSentFirstMessage = true
			m._raceStartTime = time.Now()
			confirmLine := fmt.Sprintf("Cloning %d lanes...", len(m._raceConfirmModels))
			m.History = append(m.History, confirmLine)
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			m.Viewport.GotoBottom()
			task := m._raceConfirmTask
			models := m._raceConfirmModels
			srcDir := ""
			if m.Workspace != nil {
				srcDir = m.Workspace.Source
			}
			m._raceConfirmTask = ""
			m._raceConfirmModels = nil
			return m, startRaceCmd(task, models, srcDir), true
		}
		// Any other key cancels.
		m._raceConfirmPending = false
		m._raceConfirmTask = ""
		m._raceConfirmModels = nil
		m.History = append(m.History, "Race cancelled.")
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		m.Viewport.GotoBottom()
		return m, nil, true
	}

	// --- RACE COMPARING: interactive diff/merge selection ---
	if m.RaceMode && m._raceComparing && m.Race != nil {
		return m.handleRaceComparingKey(msg)
	}

	// --- RACE MODE: intercept q (abort) and x (kill lane) ---
	if m.RaceMode && m.Race != nil {
		switch msg.String() {
		case "q", "Q":
			_ = m.Race.Cleanup()
			m.History = append(m.History, "Race aborted.")
			m.RaceMode = false
			m.Race = nil
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			m.Viewport.GotoBottom()
			return m, nil, true
		case "x", "X":
			for _, l := range m.Race.Lanes {
				if l != nil && l.Status == race.LaneRunning {
					l.Kill()
					break
				}
			}
			return m, nil, true
		}
	}

	// --- CONSULT MODE: intercept q (cancel) ---
	if m._consultActive && m._consult != nil {
		if msg.String() == "q" || msg.String() == "Q" {
			m._consultActive = false
			m.History = append(m.History, "Consult cancelled.")
			m = m.cleanupConsult()
			return m, nil, true
		}
	}

	// --- APP-LEVEL HOTKEYS (work regardless of input focus) ---
	switch msg.String() {
	case "esc":
		if m._turnInFlight || m.IsThinking {
			if m.SendFunc != nil {
				m.SendFunc(map[string]interface{}{
					"type": "interrupt",
				})
			}
			m._interruptPending = true
			m.Toast = "Interrupting..."
			m.ToastEnd = time.Now().Add(2 * time.Second)
		}
		return m, nil, true
	}

	// ── Single active approval gate ──
	// While ANY approval is pending the turn is intentionally blocked on the
	// user's y/n decision (and Ctrl+C above, which always quits). Consume
	// every other key: typing, Enter-submit, and slash commands must never be
	// able to silently destroy the pending state while the engine-side
	// operation is parked on its approval gate.
	if m.ConfirmID != "" {
		return m.handleConfirmKey(msg)
	}
	if m.SweepActive {
		return m.handleSweepKey(msg)
	}

	if msg.Paste {
		m.closeCommandPicker()
		m.insertComposerPaste(string(msg.Runes))
		return m, nil, true
	}

	switch msg.Type {
	case tea.KeyCtrlG:
		m.closeCommandPicker()
		m._manualPasteActive = true
		return m, nil, true
	case tea.KeyCtrlD:
		// Dump render metrics to file
		if m._metrics != nil {
			path := "/tmp/kyrex_render_metrics.txt"
			m._metrics.WriteReport(path)
			m.Toast = "Metrics → " + path
			m.ToastEnd = time.Now().Add(3 * time.Second)
		}
		return m, nil, true
	case tea.KeyCtrlB: // Toggle Sidebar
		m.ShowSidebar = !m.ShowSidebar
		m.applyLayout(m.recalculateLayout())
		return m, func() tea.Msg {
			return tea.WindowSizeMsg{Width: m.Width, Height: m.Height}
		}, true
	case tea.KeyCtrlT: // Toggle transcript density (quiet <-> verbose)
		if m.Verbosity == VerbosityQuiet {
			m.Verbosity = VerbosityVerbose
			m.Toast = "Transcript: verbose"
		} else {
			m.Verbosity = VerbosityQuiet
			m.Toast = "Transcript: quiet"
		}
		m.ToastEnd = time.Now().Add(3 * time.Second)
		// Rendering output changes with verbosity — invalidate every
		// render cache so the next flush rebuilds the transcript.
		m._stableHistoryContent = ""
		m._cachedViewportContent = ""
		m._cachedHistoryContent = ""
		m._historyCacheValid = false
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	case tea.KeyCtrlY: // Copy last assistant response
		if len(m.History) > 0 {
			idx := len(m.History) - 1
			for idx >= 0 && (strings.HasPrefix(m.History[idx], "_Thinking:_") ||
				strings.HasPrefix(m.History[idx], "_Thought:_") ||
				strings.HasPrefix(m.History[idx], "_Logs:_") ||
				strings.HasPrefix(m.History[idx], "> ")) {
				idx--
			}
			if idx >= 0 {
				clipboard.WriteAll(m.History[idx])
			} else {
				clipboard.WriteAll(m.History[len(m.History)-1])
			}
		}
		return m, nil, true
	case tea.KeyEnter, tea.KeyCtrlJ: // Submit on Enter or Ctrl+J
		return m.handleSubmit(msg, prevKeyTime)
	}

	return m, nil, false
}

func filterModels(all []string, filter string) []string {
	if filter == "" {
		return all
	}
	lower := strings.ToLower(filter)
	var out []string
	for _, item := range all {
		if strings.Contains(strings.ToLower(item), lower) {
			out = append(out, item)
		}
	}
	return out
}

func (m Model) handleModelPickerKey(msg tea.KeyMsg) (Model, tea.Cmd, bool) {
	switch msg.String() {
	case "esc":
		m._modelPickerActive = false
		m._modelPickerItems = nil
		m._modelPickerInput = ""
		m._modelPickerIndex = 0
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	case "up":
		if len(m._modelPickerItems) > 0 {
			m._modelPickerIndex--
			if m._modelPickerIndex < 0 {
				m._modelPickerIndex = len(m._modelPickerItems) - 1
			}
			m._modelPickerInput = ""
		}
	case "down":
		if len(m._modelPickerItems) > 0 {
			m._modelPickerIndex++
			if m._modelPickerIndex >= len(m._modelPickerItems) {
				m._modelPickerIndex = 0
			}
			m._modelPickerInput = ""
		}
	case "enter":
		idx := m._modelPickerIndex
		if m._modelPickerInput != "" {
			idx = 0
			fmt.Sscanf(m._modelPickerInput, "%d", &idx)
			idx--
		}
		if idx >= 0 && idx < len(m._modelPickerItems) {
			selected := m._modelPickerItems[idx]
			m._modelPickerActive = false
			m._modelPickerItems = nil
			m._modelPickerInput = ""
			m._modelPickerIndex = 0
			if m.SendFunc != nil {
				m.SendFunc(map[string]string{
					"type":    "command",
					"content": "/model " + selected,
				})
			}
			m.History = append(m.History, "> /model "+selected)
			m.Toast = "Model: " + selected
			m.ToastEnd = time.Now().Add(2 * time.Second)
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			return m, nil, true
		}
	case "backspace":
		if len(m._modelPickerFilter) > 0 {
			runes := []rune(m._modelPickerFilter)
			m._modelPickerFilter = string(runes[:len(runes)-1])
			m._modelPickerItems = filterModels(m._modelPickerAllItems, m._modelPickerFilter)
			m._modelPickerIndex = 0
		}
	default:
		if len(msg.String()) == 1 {
			m._modelPickerFilter += msg.String()
			m._modelPickerItems = filterModels(m._modelPickerAllItems, m._modelPickerFilter)
			m._modelPickerIndex = 0
		}
	}
	m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
	return m, nil, true
}

func filterMCPConnectors(all []MCPConnector, filter string) []MCPConnector {
	if filter == "" {
		return all
	}
	lower := strings.ToLower(filter)
	out := make([]MCPConnector, 0)
	for _, connector := range all {
		searchable := strings.Join([]string{
			connector.ID, connector.Name, connector.Description, connector.Category,
			connector.Auth.Mode, connector.Verification.Status,
		}, " ")
		if strings.Contains(strings.ToLower(searchable), lower) {
			out = append(out, connector)
		}
	}
	return out
}

func (m Model) handleMCPPickerKey(msg tea.KeyMsg) (Model, tea.Cmd, bool) {
	if m._mcpPickerDetail && len(m._mcpPickerItems) > 0 && m._mcpPickerIndex < len(m._mcpPickerItems) {
		connector := m._mcpPickerItems[m._mcpPickerIndex]
		switch strings.ToLower(msg.String()) {
		case "i":
			if !connector.Installed && connector.Command != "" {
				if m.SendFunc != nil {
					_ = m.SendFunc(map[string]string{"type": "command", "content": "/mcp install " + connector.ID})
				}
				m.Toast = "Installing " + connector.Name + "..."
				m.ToastEnd = time.Now().Add(3 * time.Second)
			}
			return m, nil, true
		case "r":
			if connector.Installed && m.SendFunc != nil {
				_ = m.SendFunc(map[string]string{"type": "command", "content": "/mcp remove " + connector.ID})
				m.Toast = "Removing " + connector.Name + "..."
				m.ToastEnd = time.Now().Add(3 * time.Second)
			}
			return m, nil, true
		case "t":
			if connector.Installed {
				if m.SendFunc != nil {
					_ = m.SendFunc(map[string]string{"type": "command", "content": "/mcp test " + connector.ID})
				}
				m._mcpTestResult = nil
				m.Toast = "Testing " + connector.Name + " connection..."
				m.ToastEnd = time.Now().Add(5 * time.Second)
			}
			return m, nil, true
		}
	}
	switch msg.String() {
	case "esc":
		if m._mcpPickerDetail {
			m._mcpPickerDetail = false
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			return m, nil, true
		}
		m._mcpPickerActive = false
		m._mcpPickerItems = nil
		m._mcpPickerInput = ""
		m._mcpPickerFilter = ""
		m._mcpPickerIndex = 0
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	case "up":
		if len(m._mcpPickerItems) > 0 {
			m._mcpPickerIndex--
			if m._mcpPickerIndex < 0 {
				m._mcpPickerIndex = len(m._mcpPickerItems) - 1
			}
			m._mcpPickerInput = ""
		}
	case "down":
		if len(m._mcpPickerItems) > 0 {
			m._mcpPickerIndex++
			if m._mcpPickerIndex >= len(m._mcpPickerItems) {
				m._mcpPickerIndex = 0
			}
			m._mcpPickerInput = ""
		}
	case "enter":
		if len(m._mcpPickerItems) > 0 && m._mcpPickerIndex < len(m._mcpPickerItems) {
			m._mcpPickerDetail = true
			m._mcpPickerInput = ""
		}
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	case "backspace":
		if len(m._mcpPickerFilter) > 0 {
			runes := []rune(m._mcpPickerFilter)
			m._mcpPickerFilter = string(runes[:len(runes)-1])
			m._mcpPickerItems = filterMCPConnectors(m._mcpPickerAllItems, m._mcpPickerFilter)
			m._mcpPickerIndex = 0
		}
	default:
		if len(msg.String()) == 1 {
			m._mcpPickerFilter += msg.String()
			m._mcpPickerItems = filterMCPConnectors(m._mcpPickerAllItems, m._mcpPickerFilter)
			m._mcpPickerIndex = 0
		}
	}
	m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
	return m, nil, true
}

// handleRaceModelPickerKey handles keyboard input while the race model multi-select picker is open.
// Terminal-safe: matches on both tea.KeyType and msg.String() values for space/enter.
func (m Model) handleRaceModelPickerKey(msg tea.KeyMsg) (Model, tea.Cmd, bool) {
	// --- ESC: cancel picker AND wizard entirely ---
	if msg.Type == tea.KeyEsc || msg.String() == "esc" {
		m._raceModelPickerActive = false
		m._raceModelPickerLoading = false
		m._raceModelPickerAll = nil
		m._raceModelPickerItems = nil
		m._raceModelPickerFilter = ""
		m._raceModelPickerIndex = 0
		m._raceModelPickerSelected = nil
		m._raceWizardStep = 0
		m._raceWizardTask = ""
		m.History = append(m.History, "Race setup cancelled.")
		m.Textarea.Reset()
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		m.Viewport.GotoBottom()
		return m, nil, true
	}

	// --- UP ---
	if msg.Type == tea.KeyUp || msg.String() == "up" {
		if len(m._raceModelPickerItems) > 0 {
			m._raceModelPickerIndex--
			if m._raceModelPickerIndex < 0 {
				m._raceModelPickerIndex = len(m._raceModelPickerItems) - 1
			}
		}
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	}

	// --- DOWN ---
	if msg.Type == tea.KeyDown || msg.String() == "down" {
		if len(m._raceModelPickerItems) > 0 {
			m._raceModelPickerIndex++
			if m._raceModelPickerIndex >= len(m._raceModelPickerItems) {
				m._raceModelPickerIndex = 0
			}
		}
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	}

	// --- SPACE: toggle selection (max 4) ---
	s := string(msg.Runes)
	isSpace := msg.Type == tea.KeySpace || s == " "
	if isSpace {
		if len(m._raceModelPickerItems) == 0 {
			return m, nil, true
		}
		idx := m._raceModelPickerIndex
		if idx < 0 || idx >= len(m._raceModelPickerItems) {
			return m, nil, true
		}
		model := m._raceModelPickerItems[idx]
		// Check if already selected
		found := -1
		for i, sel := range m._raceModelPickerSelected {
			if sel == model {
				found = i
				break
			}
		}
		if found >= 0 {
			// Deselect
			m._raceModelPickerSelected = append(m._raceModelPickerSelected[:found], m._raceModelPickerSelected[found+1:]...)
		} else {
			if len(m._raceModelPickerSelected) >= 4 {
				m.Toast = "Max 4 models per race"
				m.ToastEnd = time.Now().Add(2 * time.Second)
			} else {
				m._raceModelPickerSelected = append(m._raceModelPickerSelected, model)
			}
		}
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	}

	// --- ENTER: confirm ---
	isEnter := msg.Type == tea.KeyEnter || s == "\r" || s == "\n" || msg.String() == "enter"
	if isEnter {
		var selected []string
		if len(m._raceModelPickerSelected) > 0 {
			selected = m._raceModelPickerSelected
		} else if len(m._raceModelPickerItems) > 0 {
			idx := m._raceModelPickerIndex
			if idx >= 0 && idx < len(m._raceModelPickerItems) {
				selected = []string{m._raceModelPickerItems[idx]}
			}
		}
		if len(selected) == 0 {
			return m, nil, true
		}
		if len(selected) > 4 {
			selected = selected[:4]
		}
		// Deactivate picker
		m._raceModelPickerActive = false
		m._raceModelPickerLoading = false
		m._raceModelPickerAll = nil
		m._raceModelPickerItems = nil
		m._raceModelPickerFilter = ""
		m._raceModelPickerIndex = 0
		m._raceModelPickerSelected = nil
		// Hand off to existing confirmation flow
		m._raceWizardStep = 0
		task := m._raceWizardTask
		m._raceWizardTask = ""
		m.History = append(m.History, fmt.Sprintf("Race: %d lanes ≈ %d× token cost. y to start, any other key cancels.", len(selected), len(selected)))
		m._raceConfirmPending = true
		m._raceConfirmTask = task
		m._raceConfirmModels = selected
		m.Textarea.Reset()
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		m.Viewport.GotoBottom()
		return m, nil, true
	}

	// --- BACKSPACE: edit filter ---
	if msg.Type == tea.KeyBackspace || msg.String() == "backspace" {
		if len(m._raceModelPickerFilter) > 0 {
			runes := []rune(m._raceModelPickerFilter)
			m._raceModelPickerFilter = string(runes[:len(runes)-1])
			m._raceModelPickerItems = filterModels(m._raceModelPickerAll, m._raceModelPickerFilter)
			m._raceModelPickerIndex = 0
		}
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	}

	// --- RUNES: type-to-filter ---
	if msg.Type == tea.KeyRunes && len(msg.Runes) > 0 {
		ch := string(msg.Runes)
		// Ignore space/enter here — handled above
		if ch == " " || ch == "\r" || ch == "\n" {
			return m, nil, true
		}
		m._raceModelPickerFilter += ch
		m._raceModelPickerItems = filterModels(m._raceModelPickerAll, m._raceModelPickerFilter)
		m._raceModelPickerIndex = 0
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	}

	return m, nil, false
}

// handleConsultModelPickerKey handles keyboard input while the consult model multi-select picker is open.
// Terminal-safe: matches on both tea.KeyType and msg.String() values for space/enter.
// Max 2 selections (unlike race which allows 4).
func (m Model) handleConsultModelPickerKey(msg tea.KeyMsg) (Model, tea.Cmd, bool) {
	// --- ESC: cancel picker AND wizard entirely ---
	if msg.Type == tea.KeyEsc || msg.String() == "esc" {
		m._consultModelPickerActive = false
		m._consultModelPickerLoading = false
		m._consultModelPickerAll = nil
		m._consultModelPickerItems = nil
		m._consultModelPickerFilter = ""
		m._consultModelPickerIndex = 0
		m._consultModelPickerSelected = nil
		m._consultWizardStep = 0
		m._consultWizardTask = ""
		m.History = append(m.History, "Consult setup cancelled.")
		m.Textarea.Reset()
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		m.Viewport.GotoBottom()
		return m, nil, true
	}

	// --- UP ---
	if msg.Type == tea.KeyUp || msg.String() == "up" {
		if len(m._consultModelPickerItems) > 0 {
			m._consultModelPickerIndex--
			if m._consultModelPickerIndex < 0 {
				m._consultModelPickerIndex = len(m._consultModelPickerItems) - 1
			}
		}
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	}

	// --- DOWN ---
	if msg.Type == tea.KeyDown || msg.String() == "down" {
		if len(m._consultModelPickerItems) > 0 {
			m._consultModelPickerIndex++
			if m._consultModelPickerIndex >= len(m._consultModelPickerItems) {
				m._consultModelPickerIndex = 0
			}
		}
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	}

	// --- SPACE: toggle selection (max 2) ---
	s := string(msg.Runes)
	isSpace := msg.Type == tea.KeySpace || s == " "
	if isSpace {
		if len(m._consultModelPickerItems) == 0 {
			return m, nil, true
		}
		idx := m._consultModelPickerIndex
		if idx < 0 || idx >= len(m._consultModelPickerItems) {
			return m, nil, true
		}
		model := m._consultModelPickerItems[idx]
		// Check if already selected
		found := -1
		for i, sel := range m._consultModelPickerSelected {
			if sel == model {
				found = i
				break
			}
		}
		if found >= 0 {
			// Deselect
			m._consultModelPickerSelected = append(m._consultModelPickerSelected[:found], m._consultModelPickerSelected[found+1:]...)
		} else {
			if len(m._consultModelPickerSelected) >= 2 {
				m.Toast = "Max 2 models per consult"
				m.ToastEnd = time.Now().Add(2 * time.Second)
			} else {
				m._consultModelPickerSelected = append(m._consultModelPickerSelected, model)
			}
		}
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	}

	// --- ENTER: confirm ---
	isEnter := msg.Type == tea.KeyEnter || s == "\r" || s == "\n" || msg.String() == "enter"
	if isEnter {
		var selected []string
		if len(m._consultModelPickerSelected) > 0 {
			selected = m._consultModelPickerSelected
		} else if len(m._consultModelPickerItems) > 0 {
			idx := m._consultModelPickerIndex
			if idx >= 0 && idx < len(m._consultModelPickerItems) {
				selected = []string{m._consultModelPickerItems[idx]}
			}
		}
		if len(selected) == 0 {
			return m, nil, true
		}
		if len(selected) > 2 {
			selected = selected[:2]
		}
		// Deactivate picker
		m._consultModelPickerActive = false
		m._consultModelPickerLoading = false
		m._consultModelPickerAll = nil
		m._consultModelPickerItems = nil
		m._consultModelPickerFilter = ""
		m._consultModelPickerIndex = 0
		m._consultModelPickerSelected = nil
		// Hand off to existing confirmation flow
		m._consultWizardStep = 0
		focus := m._consultWizardTask
		m._consultWizardTask = ""
		m.History = append(m.History, fmt.Sprintf("Consult: %d helpers ≈ %d× token cost. y to start, any other key cancels.", len(selected), len(selected)))
		m._consultConfirmPending = true
		m._consultConfirmFocus = focus
		m._consultConfirmModels = selected
		m.Textarea.Reset()
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		m.Viewport.GotoBottom()
		return m, nil, true
	}

	// --- BACKSPACE: edit filter ---
	if msg.Type == tea.KeyBackspace || msg.String() == "backspace" {
		if len(m._consultModelPickerFilter) > 0 {
			runes := []rune(m._consultModelPickerFilter)
			m._consultModelPickerFilter = string(runes[:len(runes)-1])
			m._consultModelPickerItems = filterModels(m._consultModelPickerAll, m._consultModelPickerFilter)
			m._consultModelPickerIndex = 0
		}
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	}

	// --- RUNES: type-to-filter ---
	if msg.Type == tea.KeyRunes && len(msg.Runes) > 0 {
		ch := string(msg.Runes)
		// Ignore space/enter here — handled above
		if ch == " " || ch == "\r" || ch == "\n" {
			return m, nil, true
		}
		m._consultModelPickerFilter += ch
		m._consultModelPickerItems = filterModels(m._consultModelPickerAll, m._consultModelPickerFilter)
		m._consultModelPickerIndex = 0
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	}

	return m, nil, false
}

func (m Model) handleConfirmKey(msg tea.KeyMsg) (Model, tea.Cmd, bool) {
	switch msg.String() {
	case "y", "Y":
		m = m.approveConfirm()
		return m, nil, true
	case "n", "N":
		m = m.rejectConfirm()
		return m, nil, true
	case "d", "D":
		if m.isEditApproval() && m.Width > 0 && m.Height > 0 {
			if m.confirmDetails == nil {
				m.confirmDetails = m.layoutEditApprovalDetails(0)
			} else {
				m.confirmDetails = nil
			}
			return m, nil, true
		}
	}
	if m.confirmDetails != nil {
		m, cmd := m.updateEditApprovalDetails(msg)
		return m, cmd, true
	}
	return m, nil, false
}

// handleSweepKey handles y/n input for the sweep merge confirmation prompt.
// y/Y merges changes back; n/N leaves them in the recovery workspace.
func (m Model) handleSweepKey(msg tea.KeyMsg) (Model, tea.Cmd, bool) {
	switch msg.String() {
	case "y", "Y":
		// Merge exactly what was listed, not whatever Changes() reports now.
		// MergeBack re-scans the clone and would also merge work the operator
		// already had uncommitted, which they never approved.
		merged, failed := 0, []string{}
		for _, c := range m.SweepChanges {
			clonePath := filepath.Join(m.Workspace.Root, c.Path)
			if err := m.WorkspaceMgr.MergeFile(m.Workspace, clonePath); err != nil {
				failed = append(failed, c.Path+": "+err.Error())
				continue
			}
			merged++
		}
		if len(failed) > 0 {
			m.History = append(m.History,
				"⚠  Sweep merge failed for "+strconv.Itoa(len(failed))+
					" file(s):\n  "+strings.Join(failed, "\n  "))
		}
		if merged > 0 {
			m.History = append(m.History, fmt.Sprintf(
				"✅  Sweep merged %d change(s) into project.", merged))
		}
	case "n", "N":
		m.History = append(m.History, "Sweep: changes left unmerged; the recovery workspace will be retained on exit.")
	default:
		return m, nil, false
	}
	m.SweepActive = false
	m.SweepChanges = nil
	// The decision consumed the live card: no pending presentation remains.
	m._sweepCardStart, m._sweepCardEnd = 0, 0
	m._cachedViewportContent = ""
	m._stableHistoryContent = ""
	m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
	m.Viewport.GotoBottom()
	return m, nil, true
}

// handleSetupKey handles keyboard input during the setup flow.
// Returns (model, cmd, handled) where handled=true means the caller should return immediately.
func (m Model) handleSetupKey(msg tea.KeyMsg) (Model, tea.Cmd, bool) {
	switch m._setupStep {
	case 0: // Provider picker
		return m.handleSetupProviderKey(msg)
	case 1: // API key input
		return m.handleSetupAPIKeyKey(msg)
	case 2: // Model picker
		return m.handleSetupModelKey(msg)
	case 3: // Connection test
		return m.handleSetupTestKey(msg)
	case 4: // Save confirmation
		return m.handleSetupSaveKey(msg)
	}
	return m, nil, false
}

func (m Model) handleSetupProviderKey(msg tea.KeyMsg) (Model, tea.Cmd, bool) {
	switch msg.String() {
	case "esc", "q":
		m._setupActive = false
		m._setupOllama = false
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	case "1", "2", "3", "4", "5", "6":
		providerMap := map[string]struct {
			provider string
			baseURL  string
		}{
			"1": {"openai", "https://opencode.ai/zen/go/v1"},
			"2": {"openai", "https://openrouter.ai/api/v1"},
			"3": {"openai", "https://api.openai.com/v1"},
			"4": {"anthropic", "https://api.anthropic.com"},
			"5": {"", ""}, // Custom - need more input
			"6": {"openai", "http://localhost:11434/v1"},
		}
		if p, ok := providerMap[msg.String()]; ok {
			m._setupProvider = p.provider
			m._setupBaseURL = p.baseURL
			if msg.String() == "6" {
				m._setupOllama = true
				m._setupAPIKey = "ollama"
				m._setupStep = 2
				m._setupInput = ""
				m._setupCursorPos = 0
				m._setupModels = nil
				m._setupError = ""
				m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
				return m, fetchModelsCmd(m._setupProvider, m._setupAPIKey, m._setupBaseURL), true
			}
			m._setupStep = 1
			m._setupInput = ""
			m._setupCursorPos = 0
		}
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	case "enter":
		if m._setupProvider != "" {
			if m._setupOllama {
				m._setupStep = 2
			} else {
				m._setupStep = 1
			}
			m._setupInput = ""
			m._setupCursorPos = 0
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		}
		return m, nil, true
	}
	return m, nil, true
}

func (m Model) handleSetupAPIKeyKey(msg tea.KeyMsg) (Model, tea.Cmd, bool) {
	switch msg.String() {
	case "esc", "q":
		// Go back to provider selection
		m._setupStep = 0
		m._setupProvider = ""
		m._setupBaseURL = ""
		m._setupOllama = false
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	case "enter":
		input := m._setupInput
		if input == "" {
			return m, nil, true
		}
		// Check if it's an env var (ALL_CAPS)
		if len(input) > 0 && input == strings.ToUpper(input) && strings.ContainsAny(input, "ABCDEFGHIJKLMNOPQRSTUVWXYZ") {
			m._setupAPIKeyEnv = input
			m._setupAPIKey = ""
		} else {
			m._setupAPIKey = input
			m._setupAPIKeyEnv = ""
		}
		m._setupStep = 2
		m._setupInput = ""
		m._setupCursorPos = 0
		m._setupModels = nil
		m._setupError = ""
		// Fetch models in background
		return m, fetchModelsCmd(m._setupProvider, m._setupAPIKey, m._setupBaseURL), true
	case "backspace":
		if m._setupCursorPos > 0 {
			m._setupInput = m._setupInput[:m._setupCursorPos-1] + m._setupInput[m._setupCursorPos:]
			m._setupCursorPos--
		}
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	case "left":
		if m._setupCursorPos > 0 {
			m._setupCursorPos--
		}
		return m, nil, true
	case "right":
		if m._setupCursorPos < len(m._setupInput) {
			m._setupCursorPos++
		}
		return m, nil, true
	}
	if msg.Type == tea.KeyRunes {
		runes := msg.Runes
		m._setupInput = m._setupInput[:m._setupCursorPos] + string(runes) + m._setupInput[m._setupCursorPos:]
		m._setupCursorPos += len(runes)
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	}
	return m, nil, true
}

func (m Model) handleSetupModelKey(msg tea.KeyMsg) (Model, tea.Cmd, bool) {
	switch msg.String() {
	case "esc", "q":
		if m._setupCustomModel {
			// Cancel custom model input, go back to model list
			m._setupCustomModel = false
			m._setupModelFilter = ""
			m._setupFilteredModels = m._setupModels
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		} else {
			m._setupActive = false
			m._setupOllama = false
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		}
		return m, nil, true
	case "up":
		if !m._setupCustomModel && len(m._setupFilteredModels) > 0 && m._setupCursorPos > 0 {
			m._setupCursorPos--
		}
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	case "down":
		if !m._setupCustomModel && len(m._setupFilteredModels) > 0 && m._setupCursorPos < len(m._setupFilteredModels)-1 {
			m._setupCursorPos++
		}
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	case "enter":
		if m._setupCustomModel {
			// Save custom model name
			if m._setupInput != "" {
				m._setupModel = m._setupInput
				if m._setupOllama {
					m._setupStep = 4
				} else {
					m._setupStep = 3
				}
				m._setupTestResult = ""
				m._setupTestPassed = false
				m._setupCustomModel = false
				m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			}
		} else if m._setupCursorPos >= 0 && m._setupCursorPos < len(m._setupFilteredModels) {
			m._setupModel = m._setupFilteredModels[m._setupCursorPos]
			if m._setupOllama {
				m._setupStep = 4
			} else {
				m._setupStep = 3
			}
			m._setupTestResult = ""
			m._setupTestPassed = false
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		}
		return m, nil, true
	case "tab":
		// Switch to custom model input
		m._setupCustomModel = true
		m._setupInput = m._setupModel
		m._setupCursorPos = len(m._setupInput)
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	case "backspace":
		if m._setupCustomModel {
			if m._setupCursorPos > 0 {
				m._setupInput = m._setupInput[:m._setupCursorPos-1] + m._setupInput[m._setupCursorPos:]
				m._setupCursorPos--
			}
		} else if len(m._setupModelFilter) > 0 {
			m._setupModelFilter = m._setupModelFilter[:len(m._setupModelFilter)-1]
			m._setupCursorPos = 0
			// Filter models
			m.filterModels()
		}
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	case "left":
		if m._setupCustomModel && m._setupCursorPos > 0 {
			m._setupCursorPos--
		}
		return m, nil, true
	case "right":
		if m._setupCustomModel && m._setupCursorPos < len(m._setupInput) {
			m._setupCursorPos++
		}
		return m, nil, true
	}
	// Handle text input (letters, numbers, etc.)
	if msg.Type == tea.KeyRunes {
		runes := msg.Runes
		if m._setupCustomModel {
			// Custom model input
			m._setupInput = m._setupInput[:m._setupCursorPos] + string(runes) + m._setupInput[m._setupCursorPos:]
			m._setupCursorPos += len(runes)
		} else {
			// Filter input
			m._setupModelFilter += string(runes)
			m._setupCursorPos = 0
			// Filter models
			m.filterModels()
		}
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	}
	return m, nil, true
}

// filterModels filters the models list based on _setupModelFilter
func (m *Model) filterModels() {
	if m._setupModelFilter == "" {
		m._setupFilteredModels = m._setupModels
		return
	}

	filtered := []string{}
	filter := strings.ToLower(m._setupModelFilter)
	for _, model := range m._setupModels {
		if strings.Contains(strings.ToLower(model), filter) {
			filtered = append(filtered, model)
		}
	}
	m._setupFilteredModels = filtered
}

func (m Model) handleSetupTestKey(msg tea.KeyMsg) (Model, tea.Cmd, bool) {
	switch msg.String() {
	case "esc", "q":
		m._setupActive = false
		m._setupOllama = false
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	case "enter", "t":
		// Run connection test
		m._setupTestResult = "Testing connection..."
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, testConnectionCmd(m._setupProvider, m._setupAPIKey, m._setupBaseURL, m._setupModel), true
	case "s":
		// Skip test and go to save
		m._setupStep = 4
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	}
	return m, nil, true
}

func (m Model) handleSetupSaveKey(msg tea.KeyMsg) (Model, tea.Cmd, bool) {
	switch msg.String() {
	case "esc", "q":
		m._setupActive = false
		m._setupOllama = false
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	case "y", "Y":
		// Save configuration
		m._setupSaving = true
		err := saveConfig(m._setupProvider, m._setupBaseURL, m._setupAPIKey, m._setupAPIKeyEnv, m._setupModel, m._setupHeaders)
		if err != nil {
			m._setupError = "Failed to save: " + err.Error()
			m._setupSaving = false
		} else {
			m.Toast = "Configuration saved! Restart required."
			m._setupActive = false
			// Notify engine to reload config
			if m.SendFunc != nil {
				m.SendFunc(map[string]interface{}{
					"type":    "command",
					"content": "/model " + m._setupModel,
				})
			}
		}
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	case "n", "N":
		m._setupActive = false
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil, true
	}
	return m, nil, true
}

func (m Model) handleSubmit(msg tea.KeyMsg, prevKeyTime time.Time) (Model, tea.Cmd, bool) {
	prompt := m.composerText()
	input := strings.TrimSpace(prompt)
	if input == "" {
		return m, nil, true
	}
	if (m._turnInFlight || m._pendingSteers > 0) && m._raceWizardStep == 0 &&
		m._consultWizardStep == 0 && !strings.HasPrefix(input, "/") {
		return m.submitSteering(prompt)
	}
	if m._interruptPending && m.IsThinking {
		m.Toast = "Waiting for engine to cancel..."
		m.ToastEnd = time.Now().Add(2 * time.Second)
		return m, nil, true
	}
	draft, pastes := m.Textarea.Value(), m._composerPastes
	m._composerPastes = nil
	if m._raceWizardStep == 0 && m._consultWizardStep == 0 && m.handleAttachments(input) {
		return m, nil, true
	}

	// ── Race Wizard: intercept submissions while wizard is active ──
	if m._raceWizardStep > 0 {
		// Cancellation
		if input == "q" || input == "/cancel" {
			m._raceWizardStep = 0
			m._raceWizardTask = ""
			m.History = append(m.History, "> "+input)
			m.History = append(m.History, "Race setup cancelled.")
			m.Textarea.Reset()
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			m.Viewport.GotoBottom()
			return m, nil, true
		}

		if m._raceWizardStep == 1 {
			// Step 1: awaiting task description
			task := strings.TrimSpace(input)
			if task == "" {
				m.History = append(m.History, "> "+input)
				m.History = append(m.History, "Task cannot be empty — describe what the models should do:")
				m.Textarea.Reset()
				m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
				m.Viewport.GotoBottom()
				return m, nil, true
			}
			// Check for --no-overview in wizard task entry
			if strings.Contains(task, "--no-overview") {
				m._raceNoOverview = true
				task = strings.ReplaceAll(task, "--no-overview", "")
				task = strings.TrimSpace(task)
			}
			m._raceWizardTask = task
			m._raceWizardStep = 2
			m.History = append(m.History, "> "+task)
			// Try fetching models from workspace config for the picker
			prov, ak, bu := loadWorkspaceConfig(&m)
			if prov != "" {
				m._raceModelPickerLoading = true
				m.History = append(m.History, "Fetching models…")
				m.Textarea.Reset()
				m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
				m.Viewport.GotoBottom()
				return m, fetchModelsCmd(prov, ak, bu), true
			}
			m.History = append(m.History, "Models? (comma-separated, max 4 — e.g. deepseek/deepseek-v4-flash,tencent/hy3-preview)")
			m.Textarea.Reset()
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			m.Viewport.GotoBottom()
			return m, nil, true
		}

		if m._raceWizardStep == 2 {
			// Step 2: awaiting model list
			modelsStr := strings.TrimSpace(input)
			var models []string
			if modelsStr != "" {
				raw := strings.Split(modelsStr, ",")
				for _, mName := range raw {
					mName = strings.TrimSpace(mName)
					if mName != "" {
						models = append(models, mName)
					}
				}
			}
			if len(models) == 0 {
				m.History = append(m.History, "> "+input)
				m.History = append(m.History, "Models list cannot be empty. Try again (comma-separated, max 4):")
				m.Textarea.Reset()
				m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
				m.Viewport.GotoBottom()
				return m, nil, true
			}
			if len(models) > 4 {
				m.History = append(m.History, "> "+input)
				m.History = append(m.History, fmt.Sprintf("Max 4 models per race (got %d). Try again:", len(models)))
				m.Textarea.Reset()
				m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
				m.Viewport.GotoBottom()
				return m, nil, true
			}

			// Exit wizard and hand off to existing confirmation flow
			m._raceWizardStep = 0
			task := m._raceWizardTask
			m._raceWizardTask = ""
			m.History = append(m.History, "> "+modelsStr)
			m.History = append(m.History, fmt.Sprintf("Race: %d lanes ≈ %d× token cost. y to start, any other key cancels.", len(models), len(models)))
			m._raceConfirmPending = true
			m._raceConfirmTask = task
			m._raceConfirmModels = models
			m.Textarea.Reset()
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			m.Viewport.GotoBottom()
			return m, nil, true
		}
	}

	// ── Consult Wizard: intercept submissions while wizard is active ──
	if m._consultWizardStep > 0 {
		// Cancellation
		if input == "q" || input == "/cancel" {
			m._consultWizardStep = 0
			m._consultWizardTask = ""
			m.History = append(m.History, "> "+input)
			m.History = append(m.History, "Consult setup cancelled.")
			m.Textarea.Reset()
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			m.Viewport.GotoBottom()
			return m, nil, true
		}

		if m._consultWizardStep == 1 {
			// Step 1: awaiting focus text (or Enter to use recent context)
			focusText := strings.TrimSpace(input)
			m._consultWizardTask = focusText
			m._consultWizardStep = 2
			m.History = append(m.History, "> "+input)
			// Try fetching models from workspace config for the picker
			prov, ak, bu := loadWorkspaceConfig(&m)
			if prov != "" {
				m._consultModelPickerLoading = true
				m.History = append(m.History, "Fetching models…")
				m.Textarea.Reset()
				m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
				m.Viewport.GotoBottom()
				return m, fetchModelsCmd(prov, ak, bu), true
			}
			m.History = append(m.History, "Models? (comma-separated, max 2 — e.g. kimi-k2.7-code,glm-5.2)")
			m.Textarea.Reset()
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			m.Viewport.GotoBottom()
			return m, nil, true
		}

		if m._consultWizardStep == 2 {
			// Step 2: awaiting model list
			modelsStr := strings.TrimSpace(input)
			var models []string
			if modelsStr != "" {
				raw := strings.Split(modelsStr, ",")
				for _, mName := range raw {
					mName = strings.TrimSpace(mName)
					if mName != "" {
						models = append(models, mName)
					}
				}
			}
			if len(models) == 0 {
				m.History = append(m.History, "> "+input)
				m.History = append(m.History, "Models list cannot be empty. Try again (comma-separated, max 2):")
				m.Textarea.Reset()
				m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
				m.Viewport.GotoBottom()
				return m, nil, true
			}
			if len(models) > 2 {
				m.History = append(m.History, "> "+input)
				m.History = append(m.History, fmt.Sprintf("Max 2 models per consult (got %d). Try again:", len(models)))
				m.Textarea.Reset()
				m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
				m.Viewport.GotoBottom()
				return m, nil, true
			}

			// Exit wizard and hand off to confirmation flow
			m._consultWizardStep = 0
			focus := m._consultWizardTask
			m._consultWizardTask = ""
			m.History = append(m.History, "> "+modelsStr)
			m.History = append(m.History, fmt.Sprintf("Consult: %d helpers ≈ %d× token cost. y to start, any other key cancels.", len(models), len(models)))
			m._consultConfirmPending = true
			m._consultConfirmFocus = focus
			m._consultConfirmModels = models
			m.Textarea.Reset()
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			m.Viewport.GotoBottom()
			return m, nil, true
		}
	}

	if input == "/quiet" || input == "/verbose" {
		if input == "/quiet" {
			m.Verbosity = VerbosityQuiet
			m.Toast = "Transcript: quiet"
		} else {
			m.Verbosity = VerbosityVerbose
			m.Toast = "Transcript: verbose"
		}
		m.ToastEnd = time.Now().Add(3 * time.Second)
		// Same cache invalidation as the Ctrl+T toggle: the transcript
		// rendering output depends on the density setting.
		m._stableHistoryContent = ""
		m._cachedViewportContent = ""
		m._cachedHistoryContent = ""
		m._historyCacheValid = false
		m.Textarea.Reset()
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		m.Viewport.GotoBottom()
		return m, nil, true
	}

	if input == "/autoapprove" || strings.HasPrefix(input, "/autoapprove ") {
		args := strings.TrimSpace(strings.TrimPrefix(input, "/autoapprove"))
		persist := true
		switch {
		case args == "off":
			m.AutoApprove = false
			m.Toast = "Auto-approve: off"
		case args == "":
			m.AutoApprove = !m.AutoApprove
			if m.AutoApprove {
				if m.AutoApproveDelay == 0 {
					m.AutoApproveDelay = 5 * time.Second
				}
				m.Toast = fmt.Sprintf("Auto-approve: on (%ds delay)", int(m.AutoApproveDelay.Seconds()))
			} else {
				m.Toast = "Auto-approve: off"
			}
		default:
			seconds, err := strconv.Atoi(args)
			if err != nil || seconds < 1 {
				m.Toast = "Usage: /autoapprove, /autoapprove <seconds>, or /autoapprove off"
				persist = false
			} else {
				m.AutoApprove = true
				m.AutoApproveDelay = time.Duration(seconds) * time.Second
				m.Toast = fmt.Sprintf("Auto-approve: on (%ds delay)", seconds)
			}
		}
		// An explicit toggle is a user preference: persist it so it survives
		// the session and overrides the built-in default (ON).
		if persist {
			if err := saveAutoApprovePreference(m.AutoApprove); err != nil {
				m.Toast += " (preference not saved)"
			}
		}
		m.ToastEnd = time.Now().Add(3 * time.Second)
		m.Textarea.Reset()
		return m, nil, true
	}

	// Commit any pending reasoning to history before starting new turn
	// (interrupted/abandoned turn): same discrete pair format the engine
	// events use — KYREX content plus a compact Thought.
	if m.Reasoning != "" {
		m.History = append(m.History, historyThought+"\n"+m.Reasoning)
		m.Reasoning = ""
	}
	// Also commit any live answer from previous turn
	if m.CurrToken != "" {
		m.History = append(m.History, historyAssistant+"\n"+m.CurrToken)
		m.CurrToken = ""
	}

	// Clear viewport cache and refresh to show old content moved up
	m._cachedViewportContent = ""
	m._viewportDirty = true
	m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
	m.Viewport.GotoBottom()

	m.Textarea.Reset()

	// Handle /new locally — clear conversation history and reset state
	if input == "/new" {
		m._textAttachments = nil
		// Notify the Python engine to actually reset its session file
		if m.SendFunc != nil {
			m.SendFunc(map[string]string{
				"type":    "command",
				"content": "/new",
			})
		}
		// A pending engine-backed Gate A confirmation is settled as a denial
		// before /new wipes every panel — the blocked engine operation must
		// receive its decision rather than hang on its approval wait.
		m = m.resolvePendingConfirmAsDenied()
		m.History = nil
		m.Turns = nil
		m.CurrentTurn = nil
		m.CurrToken = ""
		m.Reasoning = ""
		m.CurrentTool = ""
		m.ToolArgs = ""
		m.ToolResult = ""
		m.Phase = PhaseIdle
		m.IsThinking = false
		m.IsSending = false
		m._interruptPending = false
		m._suppressEngine = false
		m._turnComplete = false
		m._turnInFlight = false
		m._pendingSteers = 0
		m._cachedViewportContent = ""
		m._viewportDirty = true
		m._stableHistoryContent = ""
		m._stableHistoryLen = 0
		m._historyCacheValid = false
		m._timerActive = false
		m.Timer = 0
		m.HasSentFirstMessage = false // /new returns to the splash
		m.ExecTree = NewExecutionTree()
		m.Timeline.Clear()
		m._progressUpdateCount = 0
		m._lastApprovalLine = ""
		m._approvalCount = 0
		m._sweepCardStart, m._sweepCardEnd = 0, 0
		m._handledChanges = nil
		m._usageStats = nil
		m._usageOverlayActive = false
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		m.Viewport.GotoBottom()
		m.Toast = "Conversation cleared"
		m.ToastEnd = time.Now().Add(2 * time.Second)
		return m, nil, true
	}

	// ── /race: start a parallel race across models ──
	if input == "/race" || strings.HasPrefix(input, "/race ") {
		m.HasSentFirstMessage = true
		if m.RaceMode {
			m.History = append(m.History, "> "+input)
			m.History = append(m.History, "A race is already in progress. Press q to abort first.")
			m.Textarea.Reset()
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			m.Viewport.GotoBottom()
			return m, nil, true
		}

		// Parse --no-overview flag (opt-out of post-merge overview injection)
		m._raceNoOverview = strings.Contains(input, "--no-overview")
		// Strip --no-overview from input for downstream parsing
		cleanInput := strings.ReplaceAll(input, "--no-overview", "")

		// Enter wizard if --models flag is absent
		rest := strings.TrimSpace(strings.TrimPrefix(cleanInput, "/race"))
		if rest == "" {
			// Bare /race → wizard step 1
			m.History = append(m.History, "> "+input)
			m._raceWizardStep = 1
			m._raceWizardTask = ""
			m.History = append(m.History, "Race task? (describe what the models should do)")
			m.Textarea.Reset()
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			m.Viewport.GotoBottom()
			return m, nil, true
		}
		if !strings.Contains(rest, "--models") {
			// /race <task> without --models → wizard step 2 with task pre-filled
			m.History = append(m.History, "> "+input)
			m._raceWizardStep = 2
			m._raceWizardTask = rest
			// Try fetching models from workspace config for the picker
			prov, ak, bu := loadWorkspaceConfig(&m)
			if prov != "" {
				m._raceModelPickerLoading = true
				m.History = append(m.History, "Fetching models…")
				m.Textarea.Reset()
				m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
				m.Viewport.GotoBottom()
				return m, fetchModelsCmd(prov, ak, bu), true
			}
			m.History = append(m.History, "Models? (comma-separated, max 4 — e.g. deepseek/deepseek-v4-flash,tencent/hy3-preview)")
			m.Textarea.Reset()
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			m.Viewport.GotoBottom()
			return m, nil, true
		}

		// Full one-line form with --models flag
		task, models, err := parseRaceCommand(cleanInput)
		if err != nil {
			m.History = append(m.History, "> "+input)
			m.History = append(m.History, "Usage: /race <task text> --models <model1>,<model2>[,...]")
			m.History = append(m.History, "Max 4 models. Example: /race Fix the bug --models gpt-4,claude-3-5-sonnet")
			m.Textarea.Reset()
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			m.Viewport.GotoBottom()
			return m, nil, true
		}
		m.History = append(m.History, "> "+input)
		m.History = append(m.History, fmt.Sprintf("Race: %d lanes ≈ %d× token cost. y to start, any other key cancels.", len(models), len(models)))
		m._raceConfirmPending = true
		m._raceConfirmTask = task
		m._raceConfirmModels = models
		m.Textarea.Reset()
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		m.Viewport.GotoBottom()
		return m, nil, true
	}

	// ── /consult: spawn helper models mid-session ──
	if input == "/consult" || strings.HasPrefix(input, "/consult ") {
		m.HasSentFirstMessage = true
		if m.RaceMode {
			m.History = append(m.History, "> "+input)
			m.History = append(m.History, "Cannot consult during an active race. Press q to abort the race first.")
			m.Textarea.Reset()
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			m.Viewport.GotoBottom()
			return m, nil, true
		}
		if m._consultActive {
			m.History = append(m.History, "> "+input)
			m.History = append(m.History, "A consult is already active. Press q to cancel it first.")
			m.Textarea.Reset()
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			m.Viewport.GotoBottom()
			return m, nil, true
		}

		// Enter wizard if --models flag is absent
		rest := strings.TrimSpace(strings.TrimPrefix(input, "/consult"))
		if rest == "" {
			// Bare /consult → wizard step 1
			m.History = append(m.History, "> "+input)
			m._consultWizardStep = 1
			m._consultWizardTask = ""
			m.History = append(m.History, "What should the helpers focus on? (Enter = use recent conversation context)")
			m.Textarea.Reset()
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			m.Viewport.GotoBottom()
			return m, nil, true
		}
		if !strings.Contains(rest, "--models") {
			// /consult <focus> without --models → wizard step 2 with focus pre-filled
			m.History = append(m.History, "> "+input)
			m._consultWizardStep = 2
			m._consultWizardTask = rest
			// Try fetching models from workspace config for the picker
			prov, ak, bu := loadWorkspaceConfig(&m)
			if prov != "" {
				m._consultModelPickerLoading = true
				m.History = append(m.History, "Fetching models…")
				m.Textarea.Reset()
				m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
				m.Viewport.GotoBottom()
				return m, fetchModelsCmd(prov, ak, bu), true
			}
			m.History = append(m.History, "Models? (comma-separated, max 2 — e.g. kimi-k2.7-code,glm-5.2)")
			m.Textarea.Reset()
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			m.Viewport.GotoBottom()
			return m, nil, true
		}

		// Full one-line form with --models flag
		focus, models, err := parseConsultCommand(input)
		if err != nil {
			m.History = append(m.History, "> "+input)
			m.History = append(m.History, err.Error())
			m.Textarea.Reset()
			m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
			m.Viewport.GotoBottom()
			return m, nil, true
		}
		m.History = append(m.History, "> "+input)
		m.History = append(m.History, fmt.Sprintf("Consult: %d helpers ≈ %d× token cost. y to start, any other key cancels.", len(models), len(models)))
		m._consultConfirmPending = true
		m._consultConfirmFocus = focus
		m._consultConfirmModels = models
		m.Textarea.Reset()
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		m.Viewport.GotoBottom()
		return m, nil, true
	}

	// ── /model: open model picker inline ──
	if input == "/model" || strings.HasPrefix(input, "/model ") {
		m.History = append(m.History, "> "+input)
		m._cachedViewportContent = ""
		m._viewportDirty = true
		m._modelPickerActive = true
		m._modelPickerLoading = true
		m._modelPickerItems = nil
		m._modelPickerCurrent = ""
		m._modelPickerIndex = 0
		m._modelPickerInput = ""
		// Trigger a fetchModels command so the picker populates
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		m.Viewport.GotoBottom()
		// Return early — don't send to engine; the picker handles the selection
		provider := m.getProvider()
		apiKey := m.getAPIKey()
		baseURL := m.getBaseURL()
		return m, fetchModelsCmd(provider, apiKey, baseURL), true
	}

	// Mobile-friendly toggle commands
	if input == ":sidebar" || input == ":w" {
		m.ShowSidebar = !m.ShowSidebar
		return m, func() tea.Msg {
			return tea.WindowSizeMsg{Width: m.Width, Height: m.Height}
		}, true
	}

	// Handle /setup command - open inline setup flow
	if input == "/setup" {
		m.History = append(m.History, "> /setup")
		m._cachedViewportContent = ""
		m._viewportDirty = true
		m._setupActive = true
		m._setupStep = 0
		m._setupOllama = false
		m._setupProvider = ""
		m._setupBaseURL = ""
		m._setupAPIKey = ""
		m._setupAPIKeyEnv = ""
		m._setupModel = ""
		m._setupModels = nil
		m._setupHeaders = ""
		m._setupTestResult = ""
		m._setupTestPassed = false
		m._setupSaving = false
		m._setupError = ""
		m._setupInput = ""
		m._setupCursorPos = 0
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		m.Viewport.GotoBottom()
		return m, nil, true
	}

	// Start session timer on first prompt
	if !m._timerActive {
		m._timerActive = true
		m.Timer = 0
	}

	// Re-enable engine messages for the new request
	m._suppressEngine = false
	if m._interruptPending {
		m.IsSending = false
		m._interruptPending = false
	}
	msgType := "chat"
	content := prompt
	if strings.HasPrefix(input, "/") {
		msgType = "command"
		content = input
	}
	historyContent := content
	withAttachments := msgType == "chat" && len(m._textAttachments) > 0
	if withAttachments {
		content = m.promptWithTextAttachments(prompt)
		historyContent += "\n[Attached: " + m.attachmentNames() + "]"
	}
	if m.SendFunc != nil {
		err := m.SendFunc(map[string]string{
			"type":    msgType,
			"content": content,
		})
		if withAttachments && err != nil {
			m._composerPastes = pastes
			m.Textarea.SetValue(draft)
			m.applyLayout(m.recalculateLayout())
			m.attachmentNotice("Could not send message. The draft and attachments are still here.")
			return m, nil, true
		}
		if err == nil {
			m._turnInFlight = true
			command, _, _ := strings.Cut(input, " ")
			if withAttachments || command == "/clear" || command == "/checkout" || command == "/branch" {
				m._textAttachments = nil
			}
		}
	}

	// Flag this as a real first chat message (not a slash command) — the
	// splash screen exits on this flag, not on len(m.History) > 0.
	if msgType == "chat" {
		m.HasSentFirstMessage = true
		if m.Width >= 110 {
			m.ShowSidebar = true
		}
		m.applyLayout(m.recalculateLayout())
	}
	m.IsSending = true
	m._sendingTick = 0
	m.History = append(m.History, "> "+historyContent)
	m.resetTurnState()
	m._viewportDirty = true
	m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
	m.Viewport.GotoBottom()
	// After submit the textarea is cleared — return to single-line height.
	m.applyLayout(m.recalculateLayout())

	return m, sendingTickCmd(), true
}

func (m Model) submitSteering(prompt string) (Model, tea.Cmd, bool) {
	content, display := prompt, prompt
	if len(m._textAttachments) > 0 {
		content = m.promptWithTextAttachments(prompt)
		display += "\n[Attached: " + m.attachmentNames() + "]"
	}
	if m.SendFunc == nil || m.SendFunc(map[string]string{
		"type": "steer", "content": content, "value": display,
	}) != nil {
		m.Toast = "Could not send the instruction. Your draft is still here."
	} else {
		m._pendingSteers++
		m.Textarea.Reset()
		m._composerPastes = nil
		m._textAttachments = nil
		m.applyLayout(m.recalculateLayout())
		m.Toast = "New instruction queued for review"
	}
	m.ToastEnd = time.Now().Add(4 * time.Second)
	return m, nil, true
}

// approveConfirm resolves the live approval gate in favour of the change. It
// is used by both the manual "y" keypress and the auto-approve timer, so an
// auto-approved gate merges and resumes exactly like a manual y.
//
// Ordering is approval AFTER a successful real-project merge: the clone
// already holds the proposed bytes (an edit gate stages them before requesting
// confirmation; the command-write gate detects a command that already ran), so
// the merge happens first and only then is approved:true sent. If the merge
// fails the gate is DENIED instead of resumed, so the engine never continues
// on top of a change that did not land.
func (m Model) approveConfirm() Model {
	switch m.ConfirmType {
	case "command_write":
		return m.settleCommandWrite(true)
	case "deletion":
		return m.settleDeletion()
	default:
		return m.settleEditGate(true)
	}
}

// rejectConfirm resolves the live approval gate against the change. The
// command-write gate reverts the exact command-introduced clone paths BEFORE
// denying, so the model continues against a clean clone; the edit gate's
// engine restores its staged bytes on denial; an unapproved deletion never
// executed at all.
func (m Model) rejectConfirm() Model {
	if m.ConfirmType == "command_write" {
		return m.settleCommandWrite(false)
	}
	m = m.sendConfirmResponse(false)
	m = m.appendCollapsedApprovalLine("\U000f0159  Rejected change to: " + m.ConfirmPath)
	m.Timeline.UpdateByID(m.ConfirmID, components.StatusWarning, "Rejected — "+m.ConfirmPath)
	return m.clearConfirmState()
}

// sendConfirmResponse delivers the protocol decision to the engine's existing
// confirmation waiter.
func (m Model) sendConfirmResponse(approved bool) Model {
	if m.SendFunc != nil {
		_ = m.SendFunc(map[string]interface{}{
			"type":     "confirm_response",
			"id":       m.ConfirmID,
			"approved": approved,
		})
	}
	return m
}

// clearConfirmState consumes the live approval state after a decision.
func (m Model) clearConfirmState() Model {
	m.confirmDetails = nil
	m.ConfirmID = ""
	m.ConfirmPath = ""
	m.ConfirmDiff = ""
	m.ConfirmType = ""
	m.ConfirmPaths = nil
	m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
	return m
}

// clonePathBaselineFilter splits a gate's real clone paths into the ones that
// may be merged/reverted and the ones that are pre-existing dirty files (the
// operator's own uncommitted work), which are never touched. The baseline is
// keyed by clone-relative path, matching rift.Changes().
func (m Model) clonePathBaselineFilter(paths []string) (kept []string, skipped []string) {
	for _, p := range paths {
		rel := p
		if m.Workspace != nil {
			if r, err := filepath.Rel(m.Workspace.Root, p); err == nil {
				rel = r
			}
		}
		if m.SweepBaseline[rel] {
			skipped = append(skipped, p)
			continue
		}
		kept = append(kept, p)
	}
	return kept, skipped
}

// settleEditGate resolves an edit/diff gate. The engine staged the proposed
// content in the clone before requesting confirmation, so the real-project
// merge runs first; approved:true is sent only when it succeeds, otherwise the
// gate is denied and the engine restores its staged bytes.
func (m Model) settleEditGate(approved bool) Model {
	if !approved {
		return m.rejectConfirm()
	}
	if m.Workspace == nil || m.Workspace.Root == m.Workspace.Source || m.WorkspaceMgr == nil {
		m = m.sendConfirmResponse(true)
		m = m.appendCollapsedApprovalLine("\U000f012c  Approved change to: " + m.ConfirmPath)
		m.Timeline.UpdateByID(m.ConfirmID, components.StatusSuccess, "Approved — "+m.ConfirmPath)
		return m.clearConfirmState()
	}
	if err := m.WorkspaceMgr.MergeFile(m.Workspace, m.ConfirmPath); err != nil {
		m = m.sendConfirmResponse(false)
		m = m.appendCollapsedApprovalLine("⚠  Merge failed, change not approved: " + err.Error())
		m.Timeline.UpdateByID(m.ConfirmID, components.StatusFailed, "Merge failed — "+m.ConfirmPath)
		return m.clearConfirmState()
	}
	m = m.sendConfirmResponse(true)
	m = m.markHandled(m.ConfirmPath)
	m = m.appendCollapsedApprovalLine("\U000f012c  Approved \u2192 merged " + filepath.Base(m.ConfirmPath) + " into project")
	m.Timeline.UpdateByID(m.ConfirmID, components.StatusSuccess, "Approved — "+m.ConfirmPath)
	return m.clearConfirmState()
}

// settleCommandWrite resolves the live command-write gate.
//
// Keep (approved==true): merge exactly the command-introduced paths into the
// real project; only after every merge succeeds is approved:true sent, so the
// engine resumes automatically. Any merge failure denies the gate instead of
// resuming.
//
// Discard (approved==false): revert exactly the command-introduced clone paths
// (pre-existing dirty files excluded) BEFORE denying, so the model continues
// against a clean clone. No pre-existing dirty file is ever merged or reverted.
func (m Model) settleCommandWrite(approved bool) Model {
	kept, skipped := m.clonePathBaselineFilter(m.ConfirmPaths)
	canReach := m.Workspace != nil && m.Workspace.Root != m.Workspace.Source && m.WorkspaceMgr != nil
	if !canReach {
		// Live-tree mode (no clone): nothing to merge or revert, but the
		// engine's waiter must still be settled so the turn can continue.
		m = m.sendConfirmResponse(approved)
		if approved {
			m = m.appendCollapsedApprovalLine("\U000f012c  Command changes kept (no clone to merge)")
			m.Timeline.UpdateByID(m.ConfirmID, components.StatusSuccess, "Kept — "+m.ConfirmPath)
		} else {
			m = m.appendCollapsedApprovalLine("\U000f0159  Command changes discarded")
			m.Timeline.UpdateByID(m.ConfirmID, components.StatusWarning, "Discarded — "+m.ConfirmPath)
		}
		return m.clearConfirmState()
	}

	if !approved {
		var failed []string
		reverted := 0
		for _, p := range kept {
			if err := m.WorkspaceMgr.RevertFile(m.Workspace, p); err != nil {
				failed = append(failed, p+": "+err.Error())
				continue
			}
			reverted++
		}
		// Revert BEFORE denying so the model continues against a clean clone.
		m = m.sendConfirmResponse(false)
		m = m.appendCollapsedApprovalLine(fmt.Sprintf(
			"\U000f0159  Command changes discarded — reverted %d clone change(s)", reverted))
		if len(skipped) > 0 {
			m = m.appendCollapsedApprovalLine(fmt.Sprintf(
				"ℹ  %d pre-existing dirty file(s) left untouched", len(skipped)))
		}
		if len(failed) > 0 {
			m = m.appendCollapsedApprovalLine("⚠  Revert failed for " + strings.Join(failed, "; "))
		}
		m.Timeline.UpdateByID(m.ConfirmID, components.StatusWarning, "Discarded — "+m.ConfirmPath)
		return m.clearConfirmState()
	}

	// All-or-nothing: MergeFiles preflights every target, snapshots each
	// destination, and rolls back every prior write if any single merge fails.
	// On failure the real project is left in its original state and the engine
	// is DENIED, never approved over a partial change.
	if err := m.WorkspaceMgr.MergeFiles(m.Workspace, kept); err != nil {
		m = m.sendConfirmResponse(false)
		m = m.appendCollapsedApprovalLine(fmt.Sprintf(
			"⚠  Command merge failed; not approved (project rolled back):\n  %s", err.Error()))
		m.Timeline.UpdateByID(m.ConfirmID, components.StatusFailed, "Merge failed — "+m.ConfirmPath)
		return m.clearConfirmState()
	}
	m = m.sendConfirmResponse(true)
	m = m.markHandled(kept...)
	m = m.appendCollapsedApprovalLine(fmt.Sprintf(
		"\U000f012c  Command changed %d file(s) — merged into project", len(kept)))
	if len(skipped) > 0 {
		m = m.appendCollapsedApprovalLine(fmt.Sprintf(
			"ℹ  %d pre-existing dirty file(s) left untouched", len(skipped)))
	}
	m.Timeline.UpdateByID(m.ConfirmID, components.StatusSuccess, "Approved — "+m.ConfirmPath)
	return m.clearConfirmState()
}

// markHandled records clone-relative paths resolved by the live gate. A prior
// decision alone is not proof that the current bytes reached the project.
func (m Model) markHandled(paths ...string) Model {
	if m._handledChanges == nil {
		m._handledChanges = map[string]bool{}
	}
	for _, p := range paths {
		rel := p
		if m.Workspace != nil {
			if r, err := filepath.Rel(m.Workspace.Root, p); err == nil {
				rel = r
			}
		}
		m._handledChanges[rel] = true
	}
	return m
}

// settleDeletion approves a deletion gate. The engine only runs the rm AFTER
// approval, so the real-tree propagation must wait for the clone deletion to
// actually happen. It polls (bounded) for the clone targets to disappear rather
// than racing a fixed sleep; DeleteFile is a safe no-op if they have not.
func (m Model) settleDeletion() Model {
	m = m.sendConfirmResponse(true)
	var resultLine string
	if m.Workspace != nil && m.Workspace.Root != m.Workspace.Source && m.WorkspaceMgr != nil {
		if len(m.ConfirmPaths) == 0 {
			resultLine = "⚠  Deletion approved in the clone, but no target paths were provided; real-tree propagation skipped"
		} else {
			m.waitForCloneDeletions(m.ConfirmPaths, 3*time.Second)
			var failed []string
			for _, p := range m.ConfirmPaths {
				if err := m.WorkspaceMgr.DeleteFile(m.Workspace, p); err != nil {
					failed = append(failed, err.Error())
				}
			}
			if len(failed) > 0 {
				resultLine = "⚠  Deletion merge failed: " + strings.Join(failed, "; ")
			} else {
				resultLine = "\U000f012c  Approved deletion merged into project"
			}
		}
	} else {
		resultLine = "\U000f012c  Approved change to: " + m.ConfirmPath
	}
	m = m.appendCollapsedApprovalLine(resultLine)
	m.Timeline.UpdateByID(m.ConfirmID, components.StatusSuccess, "Approved — "+m.ConfirmPath)
	return m.clearConfirmState()
}

// waitForCloneDeletions blocks until every path is gone from the clone or the
// deadline passes.
func (m Model) waitForCloneDeletions(paths []string, timeout time.Duration) {
	deadline := time.Now().Add(timeout)
	for {
		allGone := true
		for _, p := range paths {
			if _, err := os.Lstat(p); err == nil {
				allGone = false
				break
			}
		}
		if allGone || time.Now().After(deadline) {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// appendCollapsedApprovalLine adds a result line to History, collapsing
// repeated identical lines with a ×N counter.
func (m Model) appendCollapsedApprovalLine(line string) Model {
	if line == m._lastApprovalLine && len(m.History) > 0 {
		m._approvalCount++
		// Update the last History entry with the new count
		m.History[len(m.History)-1] = line + " ×" + fmt.Sprintf("%d", m._approvalCount)
	} else {
		// Flush previous count if any — not needed since it's already updated in-place
		m._lastApprovalLine = line
		m._approvalCount = 1
		m.History = append(m.History, line)
	}
	return m
}

// handleRaceComparingKey handles keys during the race comparing/merge phase.
// When viewing a diff or gate output: Esc returns to table, arrows/PgUp/PgDown scroll.
// When on the table: Up/Down highlight, number views diff, g views gate output,
// m merges, d/q discard.
func (m Model) handleRaceComparingKey(msg tea.KeyMsg) (Model, tea.Cmd, bool) {
	msgStr := msg.String()

	// ── Gate output viewing mode ─────────────────────────────────────
	if m._raceViewingGate >= 0 {
		switch {
		case msgStr == "esc" || msgStr == "Escape":
			m._raceViewingGate = -1
			m._raceGateScroll = 0
			return m, nil, true
		case msgStr == "up":
			if m._raceGateScroll > 0 {
				m._raceGateScroll--
			}
			return m, nil, true
		case msgStr == "down":
			m._raceGateScroll++
			return m, nil, true
		case msgStr == "pgup":
			m._raceGateScroll -= m.Height / 2
			if m._raceGateScroll < 0 {
				m._raceGateScroll = 0
			}
			return m, nil, true
		case msgStr == "pgdown":
			m._raceGateScroll += m.Height / 2
			return m, nil, true
		case msgStr == "home":
			m._raceGateScroll = 0
			return m, nil, true
		case msgStr == "end":
			m._raceGateScroll = 1 << 30
			return m, nil, true
		}

		// d/q still work from gate view
		if msgStr == "d" || msgStr == "D" || msgStr == "q" || msgStr == "Q" {
			m.History = append(m.History, "Race discarded.")
			m = m.discardRace()
			return m, nil, true
		}

		// m works from gate view too
		if msgStr == "m" || msgStr == "M" {
			var mergeCmd tea.Cmd
			m, mergeCmd = m.executeMerge()
			return m, mergeCmd, true
		}

		return m, nil, true
	}

	// ── Diff viewing mode ────────────────────────────────────────────
	if m._raceViewingDiff >= 0 {
		switch {
		case msgStr == "esc" || msgStr == "Escape":
			m._raceViewingDiff = -1
			m._raceDiffScroll = 0
			return m, nil, true
		case msgStr == "up":
			if m._raceDiffScroll > 0 {
				m._raceDiffScroll--
			}
			return m, nil, true
		case msgStr == "down":
			m._raceDiffScroll++
			return m, nil, true
		case msgStr == "pgup":
			m._raceDiffScroll -= m.Height / 2
			if m._raceDiffScroll < 0 {
				m._raceDiffScroll = 0
			}
			return m, nil, true
		case msgStr == "pgdown":
			m._raceDiffScroll += m.Height / 2
			return m, nil, true
		case msgStr == "home":
			m._raceDiffScroll = 0
			return m, nil, true
		case msgStr == "end":
			m._raceDiffScroll = 1 << 30 // large value, clamped in render
			return m, nil, true
		}

		// Number key matching current viewing lane returns to table
		if msg.Type == tea.KeyRunes && len(msg.Runes) > 0 {
			if n, err := strconv.Atoi(msgStr); err == nil && n == m._raceViewingDiff {
				m._raceViewingDiff = -1
				m._raceDiffScroll = 0
				return m, nil, true
			}
		}

		// d/q still work from diff view
		if msgStr == "d" || msgStr == "D" || msgStr == "q" || msgStr == "Q" {
			m.History = append(m.History, "Race discarded.")
			m = m.discardRace()
			return m, nil, true
		}

		// m works from diff view too
		if msgStr == "m" || msgStr == "M" {
			var mergeCmd tea.Cmd
			m, mergeCmd = m.executeMerge()
			return m, mergeCmd, true
		}

		return m, nil, true
	}

	// ── Table mode ───────────────────────────────────────────────────

	// Count lanes for dynamic range
	nLanes := len(m.Race.Lanes)

	switch {
	case msgStr == "esc" || msgStr == "Escape":
		// In comparing state, esc does nothing on the table (use d/q to exit)
		return m, nil, true

	case msgStr == "up":
		// Move highlight up, skipping non-mergeable lanes
		for i := m._raceHighlight - 1; i >= 0; i-- {
			if m.Race.Lanes[i] != nil && m.Race.Lanes[i].Status == race.LaneDone {
				m._raceHighlight = i
				break
			}
		}
		return m, nil, true

	case msgStr == "down":
		// Move highlight down, skipping non-mergeable lanes
		for i := m._raceHighlight + 1; i < nLanes; i++ {
			if m.Race.Lanes[i] != nil && m.Race.Lanes[i].Status == race.LaneDone {
				m._raceHighlight = i
				break
			}
		}
		return m, nil, true

	case msgStr == "d" || msgStr == "D" || msgStr == "q" || msgStr == "Q":
		m.History = append(m.History, "Race discarded.")
		m = m.discardRace()
		return m, nil, true

	case msgStr == "m" || msgStr == "M":
		if m._raceMergePending {
			// Already merging
			return m, nil, true
		}
		// executeMerge returns (Model, tea.Cmd) — add true for handled
		var mergeCmd tea.Cmd
		m, mergeCmd = m.executeMerge()
		return m, mergeCmd, true

	case msgStr == "g" || msgStr == "G":
		// View gate output for highlighted lane
		hl := m._raceHighlight
		if hl >= 0 && hl < len(m.Race.Lanes) && m.Race.Lanes[hl] != nil {
			if _, hasGate := m._raceGateOutput[hl]; hasGate {
				m._raceViewingGate = hl
				m._raceGateScroll = 0
			}
		}
		return m, nil, true
	}

	// Number key: toggle diff view for that lane
	if msg.Type == tea.KeyRunes && len(msg.Runes) > 0 {
		if n, err := strconv.Atoi(msgStr); err == nil && n >= 1 && n <= nLanes {
			laneIdx := n - 1
			if m.Race.Lanes[laneIdx] != nil && m.Race.Lanes[laneIdx].Status == race.LaneDone {
				if m._raceViewingDiff == laneIdx {
					m._raceViewingDiff = -1
					m._raceDiffScroll = 0
				} else {
					m._raceViewingDiff = laneIdx
					m._raceDiffScroll = 0
				}
			}
			return m, nil, true
		}
	}

	return m, nil, true
}

// executeMerge starts a merge for the currently highlighted lane.
// Returns a cmd that will produce a RaceMergeResultMsg.
func (m Model) executeMerge() (Model, tea.Cmd) {
	idx := m._raceHighlight
	if idx < 0 || idx >= len(m.Race.Lanes) {
		m.History = append(m.History, "No lane selected for merge.")
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil
	}
	l := m.Race.Lanes[idx]
	if l == nil {
		m.History = append(m.History, "Selected lane is nil.")
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil
	}
	if l.Status != race.LaneDone {
		m.History = append(m.History, fmt.Sprintf("Lane %d (%s) status is %s — must be 'done' to merge.", l.ID, l.Model, l.Status))
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil
	}

	sourceDir := ""
	if m.Workspace != nil {
		sourceDir = m.Workspace.Source
	}
	if sourceDir == "" {
		m.History = append(m.History, "No workspace source directory — cannot determine merge target.")
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil
	}
	if m.WorkspaceMgr == nil {
		m.History = append(m.History, "Workspace manager not available — cannot merge.")
		m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
		return m, nil
	}

	m._raceMergePending = true
	mergeMsg := fmt.Sprintf("Merging Lane %d (%s)...", l.ID, l.Model)
	if gated, ok := m._raceGates[l.ID]; ok && !gated {
		mergeMsg += " (gate FAILED — merging anyway)"
	}
	m.History = append(m.History, mergeMsg)
	m.Viewport.SetContent(m.FullViewportContent(m.Viewport.Width))
	return m, mergeLaneCmd(m.Race, idx, sourceDir, m.WorkspaceMgr)
}
