package vmpal

import (
	"context"
	"fmt"
	"sync"
	"time"
)

// DesktopStep describes one completed desktop call. A false OK means the
// action was not confirmed. Its effects may still be visible in the guest.
// Arguments, responses and error messages are never recorded here.
type DesktopStep struct {
	Action    string `json:"action"`
	ElapsedMS int64  `json:"elapsedMs"`
	OK        bool   `json:"ok"`
}

// Computer is copied by value. Only copies of the same session share history.
type desktopHistory struct {
	mu    sync.Mutex
	steps []DesktopStep
}

func (h *desktopHistory) record(action string, started time.Time, err *error) {
	if h == nil {
		return
	}
	step := DesktopStep{Action: action, ElapsedMS: time.Since(started).Milliseconds(), OK: *err == nil}
	h.mu.Lock()
	defer h.mu.Unlock()
	if len(h.steps) == 32 {
		copy(h.steps, h.steps[1:])
		h.steps = h.steps[:len(h.steps)-1]
	}
	h.steps = append(h.steps, step)
}

func (h *desktopHistory) snapshot() []DesktopStep {
	if h == nil {
		return []DesktopStep{}
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	return append([]DesktopStep{}, h.steps...)
}

// FailureDiagnostics holds a best-effort snapshot in memory. Screenshot,
// Tree and Result can contain secrets. Access them explicitly and review
// before sharing. Formatting and JSON serialization omit the raw artifacts.
type FailureDiagnostics struct {
	CapturedAt  time.Time      `json:"capturedAt"`
	Steps       []DesktopStep  `json:"steps"` // Latest 32 calls, oldest first.
	Unavailable []string       `json:"unavailable"`
	Screenshot  []byte         `json:"-"`
	Tree        map[string]any `json:"-"`
	Result      *Result        `json:"-"`
}

func (d FailureDiagnostics) String() string {
	return fmt.Sprintf("vmpal.FailureDiagnostics{capturedAt:%s steps:%+v unavailable:%v}", d.CapturedAt.Format(time.RFC3339Nano), d.Steps, d.Unavailable)
}

func (d FailureDiagnostics) GoString() string { return d.String() }

// CaptureFailure collects the current desktop and an optional command result.
// Call it on failure before deleting the sandbox. The two reads are independent.
// Missing artifacts are listed by name. Nothing is written to disk or uploaded.
func (c Computer) CaptureFailure(ctx context.Context, result *Result) *FailureDiagnostics {
	d := &FailureDiagnostics{CapturedAt: time.Now().UTC(), Steps: c.history.snapshot(), Unavailable: []string{}, Result: result}
	c.history = nil // The diagnostic reads on this value copy are not user actions.
	if png, err := c.Screenshot(ctx); err == nil {
		d.Screenshot = png
	} else {
		d.Unavailable = append(d.Unavailable, "screenshot")
	}
	if tree, err := c.Tree(ctx); err == nil {
		d.Tree = tree
	} else {
		d.Unavailable = append(d.Unavailable, "tree")
	}
	return d
}
