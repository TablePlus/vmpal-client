package vmpal

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync/atomic"
	"testing"
)

const failureKey = "vmpal_sk_should_not_be_saved"

type recordingFixture struct {
	starts, stops, downloads, deletes atomic.Int32
	failStop, failDelete              bool
}

func (f *recordingFixture) desktop(t *testing.T) Computer {
	t.Helper()
	const path = "/sandboxes/vm_box"
	const recordings = path + "/recordings"
	const item = recordings + "/" + testRecordingID
	const fields = `"id":"` + testRecordingID + `","fps":6,"startedAt":"2026-01-01T01:02:03Z"`
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.Method + " " + r.URL.Path {
		case "GET " + path:
			fmt.Fprint(w, "{\"id\":\"vm_box\",\"state\":\"ready\",\"class\":\"vm\"}")
		case "POST " + recordings + "/start":
			f.starts.Add(1)
			fmt.Fprintf(w, "{%s,\"state\":\"recording\",\"bytes\":0,\"durationMs\":0}", fields)
		case "POST " + item + "/stop":
			f.stops.Add(1)
			if f.failStop {
				http.Error(w, failureKey, 409)
				return
			}
			fmt.Fprintf(w, "{%s,\"state\":\"ready\",\"bytes\":%d,\"durationMs\":700,\"error\":%q}", fields, len(testRecordingMP4), failureKey)
		case "GET " + item + "/download":
			f.downloads.Add(1)
			w.Header().Set("Content-Type", "video/mp4")
			fmt.Fprint(w, testRecordingMP4)
		case "POST " + path + "/computer":
			var req struct{ Action string }
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				t.Error(err)
				return
			}
			switch req.Action {
			case "type":
				fmt.Fprint(w, "{\"ok\":true}")
			case "screenshot":
				fmt.Fprint(w, "\x89PNG\r\n\x1a\npixels")
			case "tree":
				fmt.Fprintf(w, "{\"screen\":{\"width\":720,\"height\":480},\"windows\":[{\"title\":%q,\"elements\":[{\"name\":%q,\"role\":\"button\",\"x\":2},{\"role\":%q}]}]}", failureKey, failureKey, failureKey)
			default:
				t.Error(req.Action)
			}
		case "DELETE " + item:
			f.deletes.Add(1)
			if f.failDelete {
				http.Error(w, failureKey, 500)
				return
			}
			fmt.Fprint(w, "{\"ok\":true}")
		default:
			t.Error(r.Method, r.URL.Path)
			http.NotFound(w, r)
		}
	}))
	t.Cleanup(server.Close)
	client := &Client{URL: server.URL, Key: failureKey}
	box, err := client.Connect(t.Context(), "vm_box")
	if err != nil {
		t.Fatal(err)
	}
	return box.Computer
}

func TestRecordOnFailure(t *testing.T) {
	f := new(recordingFixture)
	ui := f.desktop(t)
	root := t.TempDir()
	if err := ui.RecordOnFailure(t.Context(), "", nil, func() error { t.Fatal("ran with bad directory"); return nil }); err == nil || f.starts.Load() != 0 {
		t.Fatal("invalid directory")
	}
	if err := ui.RecordOnFailure(t.Context(), root, nil, func() error { return nil }); err != nil {
		t.Fatal(err)
	}
	if entries, _ := os.ReadDir(root); len(entries) != 0 || f.downloads.Load() != 0 || f.deletes.Load() != 1 {
		t.Fatal("success did not discard")
	}
	original := errors.New(failureKey)
	for _, tree := range []bool{false, true} {
		ctx, cancel := context.WithCancel(t.Context())
		err := ui.RecordOnFailure(ctx, root, &FailureRecordingOptions{FPS: 6, IncludeTree: tree}, func() error {
			if err := ui.Type(ctx, failureKey); err != nil {
				t.Fatal(err)
			}
			cancel()
			return original
		})
		cancel()
		if err != original {
			t.Fatalf("lost original failure: %v", err)
		}
	}
	folders, _ := os.ReadDir(root)
	if len(folders) != 2 || f.deletes.Load() != 3 || f.downloads.Load() != 2 {
		t.Fatal("expected two saved recordings and no leftover clips")
	}
	trees := 0
	for _, folder := range folders {
		if !folder.IsDir() || !strings.HasPrefix(folder.Name(), "vmpal-failure-") {
			t.Fatal("invalid directory")
		}
		dir := filepath.Join(root, folder.Name())
		if info, _ := folder.Info(); runtime.GOOS != "windows" && info.Mode().Perm() != 0700 {
			t.Fatal("directory permissions")
		}
		files, _ := os.ReadDir(dir)
		if len(files) < 3 {
			t.Fatal("missing evidence")
		}
		for _, file := range files {
			if info, _ := file.Info(); runtime.GOOS != "windows" && info.Mode().Perm() != 0600 {
				t.Fatal("file permissions")
			}
			raw, err := os.ReadFile(filepath.Join(dir, file.Name()))
			if err != nil || strings.Contains(string(raw), failureKey) {
				t.Fatal("sensitive data in evidence")
			}
			switch file.Name() {
			case "recording.mp4":
				if string(raw) != testRecordingMP4 {
					t.Fatal("bad video")
				}
			case "screenshot.png":
				if string(raw) != "\x89PNG\r\n\x1a\npixels" {
					t.Fatal("bad screenshot")
				}
			case "tree.json":
				trees++
				if !strings.Contains(string(raw), "button") {
					t.Fatal("no controls")
				}
			case "diagnostics.json":
				var report FailureDiagnostics
				if json.Unmarshal(raw, &report) != nil || len(report.Unavailable) != 0 || len(report.Steps) == 0 || report.Steps[0].Action != "type" {
					t.Fatal("bad timeline")
				}
			default:
				t.Fatal("unexpected artifact")
			}
		}
	}
	if trees != 1 {
		t.Fatal("tree should be opt-in")
	}
}

func TestRecordOnFailurePreservesPanicAndCleanup(t *testing.T) {
	f := &recordingFixture{failStop: true, failDelete: true}
	ui := f.desktop(t)
	root := t.TempDir()
	original := errors.New("test failure")
	func() {
		defer func() {
			if recover() != original {
				t.Fatal("lost panic")
			}
		}()
		_ = ui.RecordOnFailure(t.Context(), root, nil, func() error { panic(original) })
	}()
	if f.deletes.Load() != 1 || f.stops.Load() != 2 || f.downloads.Load() != 0 {
		t.Fatal("missing cleanup")
	}
	files, _ := filepath.Glob(filepath.Join(root, "*", "diagnostics.json"))
	if len(files) != 1 {
		t.Fatal("no partial report")
	}
	data, _ := os.ReadFile(files[0])
	if !strings.Contains(string(data), "recording") || strings.Contains(string(data), failureKey) {
		t.Fatal("bad partial report")
	}
	if err := ui.RecordOnFailure(t.Context(), root, nil, func() error { return nil }); err == nil || !strings.Contains(err.Error(), "discard") {
		t.Fatal("discard error hidden")
	}
}
