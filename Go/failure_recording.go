package vmpal

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// FailureRecordingOptions uses the same defaults as RecordingOptions.
// IncludeTree saves layout and common control roles without arbitrary UI strings.
type FailureRecordingOptions struct {
	FPS         int
	MaxSeconds  int
	Cursor      *bool
	IncludeTree bool
}

// RecordOnFailure records one desktop test. If run returns an error or panics,
// save private artifacts in a new subdirectory of directory on this computer.
// The original failure takes precedence over any capture or cleanup errors.
// Screenshots and videos may contain sensitive data.
func (c Computer) RecordOnFailure(ctx context.Context, directory string, opts *FailureRecordingOptions, run func() error) (err error) {
	if run == nil {
		return errors.New("specify a desktop test callback")
	}
	info, statErr := os.Stat(directory)
	if strings.TrimSpace(directory) == "" || statErr != nil || !info.IsDir() {
		return errors.New("specify an existing directory for failure artifacts")
	}
	root, err := filepath.Abs(directory)
	if err != nil {
		return err
	}
	var options FailureRecordingOptions
	if opts != nil {
		options = *opts
	}
	clips := c.Recordings()
	started, err := clips.Start(ctx, &RecordingOptions{FPS: options.FPS, MaxSeconds: options.MaxSeconds, Cursor: options.Cursor})
	if err != nil {
		return err
	}
	// Test deadlines are a common reason to capture. Bound cleanup separately
	// and use a success flag so a panic unwinding the callback still records.
	succeeded := false
	defer func() {
		cleanup := context.WithoutCancel(ctx)
		defer func() {
			deleting, cancel := context.WithTimeout(cleanup, 15*time.Second)
			defer cancel()
			if deleteErr := clips.Delete(deleting, started.ID); deleteErr != nil && succeeded {
				err = errors.New("could not discard the recording. Check this clone's recordings")
			}
		}()
		var clip *Recording
		for range 2 {
			// Stop is idempotent even if its first reply was lost.
			stopping, cancel := context.WithTimeout(cleanup, 15*time.Second)
			item, stopErr := clips.Stop(stopping, started.ID)
			cancel()
			if stopErr == nil {
				clip = item
				break
			}
		}
		if !succeeded {
			c.saveFailure(cleanup, root, clip, options.IncludeTree)
		}
	}()
	err = run()
	succeeded = err == nil
	return err
}

func (c Computer) saveFailure(ctx context.Context, root string, clip *Recording, includeTree bool) {
	capturing, cancel := context.WithTimeout(ctx, 15*time.Second)
	report := c.CaptureFailure(capturing, nil)
	cancel()
	directory, err := os.MkdirTemp(root, "vmpal-failure-")
	if err != nil {
		return
	}
	folder, err := os.OpenRoot(directory)
	if err != nil {
		return
	}
	defer folder.Close()
	save := func(name string, data []byte) bool {
		f, err := folder.OpenFile(name, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
		if err != nil {
			return false
		}
		_, err = f.Write(data)
		if f.Close() != nil || err != nil {
			_ = folder.Remove(name)
			return false
		}
		return true
	}
	if report.Screenshot != nil && !save("screenshot.png", report.Screenshot) {
		report.Unavailable = append(report.Unavailable, "screenshot")
	}
	if includeTree && report.Tree != nil {
		data, err := desktopLayout(report.Tree)
		if err != nil || !save("tree.json", data) {
			report.Unavailable = append(report.Unavailable, "tree")
		}
	}
	saved := false
	if clip != nil && clip.State == "ready" {
		downloading, cancel := context.WithTimeout(ctx, 85*time.Second)
		data, err := c.Recordings().Download(downloading, clip.ID)
		cancel()
		saved = err == nil && int64(len(data)) == clip.Bytes && save("recording.mp4", data)
	}
	if !saved {
		report.Unavailable = append(report.Unavailable, "recording")
	}
	// FailureDiagnostics has explicit JSON exclusions for all raw artifacts.
	if metadata, err := json.MarshalIndent(report, "", "  "); err == nil {
		save("diagnostics.json", metadata)
	}
}

// Keep only numbers and known roles. A window title, label, URL or even an
// unfamiliar field in a future host response can contain a secret.
func desktopLayout(tree map[string]any) ([]byte, error) {
	var src struct {
		Screen DisplayInfo
		desktopElements
	}
	raw, err := json.Marshal(tree)
	if err != nil {
		return nil, err
	}
	if err = json.Unmarshal(raw, &src); err != nil {
		return nil, err
	}
	controls := func(items []Element) []map[string]any {
		out := make([]map[string]any, 0, len(items))
		for _, item := range items {
			control := map[string]any{"x": item.X, "y": item.Y, "width": item.Width, "height": item.Height}
			switch item.Role {
			case "button", "text field", "checkbox", "link", "menu", "list", "image", "tab", "slider":
				control["role"] = item.Role
			}
			out = append(out, control)
		}
		return out
	}
	windows := make([]map[string]any, 0, len(src.Windows))
	for _, window := range src.Windows {
		layout := map[string]any{"elements": controls(window.Elements)}
		if len(window.Box) == 4 {
			layout["box"] = window.Box
		}
		windows = append(windows, layout)
	}
	return json.Marshal(map[string]any{
		"screen": src.Screen, "windows": windows,
		"prompt": map[string]any{"elements": controls(src.Prompt.Elements)}, "shell": controls(src.Shell),
	})
}
