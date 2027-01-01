package vmpal

import (
	"archive/tar"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestKeyedImageRetry(t *testing.T) {
	var key atomic.Value
	var starts atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer client" {
			t.Error("missing client key")
		}
		switch r.Method + " " + r.URL.Path {
		case "POST /sandboxes":
			var req map[string]any
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				t.Error(err)
				return
			}
			if req["cpu"] != 1.5 || req["memory_mib"] != float64(4096) || req["disk_mib"] != float64(8192) ||
				req["cpu_arch"] != "arm64" || req["network_policy"] != nil || req["hold"] != nil || req["idempotency_key"] == nil {
				t.Errorf("incorrect options: %v", req)
			}
			if key.Load() == nil {
				key.Store(req["idempotency_key"])
				conn, _, err := w.(http.Hijacker).Hijack()
				if err != nil {
					t.Error(err)
					return
				}
				conn.Close()
				return
			}
			if key.Load() != req["idempotency_key"] {
				t.Error("retry changed the create key")
			}
			fmt.Fprint(w, `{"id":"box","status":"running","toolbox_proxy_url":"http://invalid.invalid/"}`)
		case "POST /toolbox/box/processes":
			starts.Add(1)
			conn, _, err := w.(http.Hijacker).Hijack()
			if err != nil {
				t.Error(err)
				return
			}
			conn.Close()
		default:
			t.Errorf("unexpected request %s", r.URL)
			w.WriteHeader(400)
		}
	}))
	defer srv.Close()
	client := Client{URL: srv.URL, Key: "client"}
	box, err := client.Create(t.Context(), "alpine", &CreateOptions{CPUs: 3, MemoryMB: 4096, DiskGB: 8, Platform: "linux/arm64", Network: "internet"})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := box.Start(t.Context(), []string{"echo"}, nil); err == nil || starts.Load() != 1 {
		t.Fatalf("non-idempotent process was replayed: %d attempts, %v", starts.Load(), err)
	}
}

func TestToolboxProcess(t *testing.T) {
	var sent atomic.Bool
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.Method + " " + r.URL.Path {
		case "POST /toolbox/box/processes":
			var req map[string]any
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req["cwd"] != "/workspace/tmp" || req["stdin"] != "open" || r.URL.Query().Get("waitMs") != "0" {
				t.Errorf("process: %v, %v", req, err)
			}
			fmt.Fprint(w, `{"id":"pid","state":"running","logs":{"frames":[{"channel":"stdout","data":"a"},{"channel":"stderr","data":"b"}],"nextCursor":"2"}}`)
		case "POST /toolbox/box/processes/pid/stdin":
			var req struct {
				Data string
				EOF  bool
			}
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.Data != "input" || !req.EOF {
				t.Errorf("stdin: %v, %v", req, err)
			}
			sent.Store(true)
			w.WriteHeader(204)
		case "GET /toolbox/box/processes/pid/logs":
			if !sent.Load() {
				t.Error("no stdin")
			}
			switch r.URL.Query().Get("cursor") {
			case "2":
				w.WriteHeader(409)
			case "0":
				fmt.Fprint(w, `{"frames":[{"channel":"stdout","data":"c"}],"nextCursor":"5","eof":true}`)
			default:
				t.Error("unexpected cursor")
				w.WriteHeader(400)
			}
		case "GET /toolbox/box/processes/pid":
			fmt.Fprint(w, `{"id":"pid","state":"terminal","reason":"exited","exitCode":0,"startedAt":"2026-02-01T02:03:04Z","exitedAt":"2026-02-01T02:03:05Z"}`)
		default:
			t.Errorf("unexpected request %s", r.URL)
			w.WriteHeader(400)
		}
	}))
	defer srv.Close()
	box := (&Client{URL: srv.URL, Key: "client", keyed: true}).sandbox("box", false)
	var chunks string
	onChunk := func(s string) { chunks += s }
	result, err := box.Exec(t.Context(), []string{"cat"}, &ExecOptions{Cwd: "tmp", Stdin: "input", OnStdout: onChunk, OnStderr: onChunk})
	if err != nil || !result.OK || !result.Truncated || result.Stdout != "ac" || result.Stderr != "b" || result.Seconds != 1 || chunks != "abc" {
		t.Fatalf("result: %+v, %v, chunks: %q", result, err, chunks)
	}
}

func TestToolboxCancel(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.Method + " " + r.URL.Path {
		case "POST /toolbox/box/processes":
			fmt.Fprint(w, `{"id":"p","state":"running"}`)
		case "POST /toolbox/box/processes/p/signals":
			var signal struct{ Signal, EscalateTo string }
			if err := json.NewDecoder(r.Body).Decode(&signal); err != nil || signal.Signal != "SIGTERM" || signal.EscalateTo != "SIGKILL" {
				t.Errorf("invalid signal: %+v, %v", signal, err)
			}
			w.WriteHeader(204)
		case "GET /toolbox/box/processes/p/logs":
			fmt.Fprint(w, `{"frames":[],"eof":true}`)
		case "GET /toolbox/box/processes/p":
			fmt.Fprint(w, `{"id":"p","state":"terminal","reason":"signaled","signal":"SIGTERM"}`)
		default:
			t.Errorf("unexpected request %s", r.URL)
			w.WriteHeader(400)
		}
	}))
	defer srv.Close()
	box := (&Client{URL: srv.URL, Key: "client", keyed: true}).sandbox("box", false)
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	cmd, err := box.Start(ctx, []string{"sleep", "60"}, nil)
	if err != nil {
		t.Fatal(err)
	}
	result, err := cmd.Cancel(ctx)
	if err != nil || result.OK || result.State != "cancelled" {
		t.Fatalf("result: %+v, %v", result, err)
	}
}

func TestToolboxTreeTransfer(t *testing.T) {
	src := t.TempDir()
	if err := os.WriteFile(filepath.Join(src, "file"), []byte("content"), 0644); err != nil {
		t.Fatal(err)
	}
	var cleanups, commands atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		path := r.URL.Query().Get("path")
		switch r.Method + " " + r.URL.Path {
		case "POST /toolbox/box/files/upload":
			f, header, err := r.FormFile("file")
			if err != nil {
				t.Error(err)
				return
			}
			defer f.Close()
			if !strings.HasPrefix(path, "/tmp/.vmpal-") || r.URL.Query().Get("atomic") != "true" || header.Filename != "upload" {
				t.Error("invalid archive upload")
			}
			tr := tar.NewReader(f)
			h, err := tr.Next()
			if err != nil || h.Name != "file" {
				t.Errorf("invalid archive: %+v, %v", h, err)
				return
			}
			data, err := io.ReadAll(tr)
			if err != nil || string(data) != "content" {
				t.Error("invalid file contents")
			}
		case "POST /toolbox/box/files/folder":
			if path != "/workspace/result" {
				t.Error(path)
			}
			w.WriteHeader(204)
		case "POST /toolbox/box/processes":
			var req struct{ Argv []string }
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil || len(req.Argv) < 5 || req.Argv[0] != "tar" {
				t.Error("expected tar command")
				return
			}
			commands.Add(1)
			fmt.Fprint(w, `{"id":"p","state":"terminal","exitCode":0,"logs":{"eof":true}}`)
		case "GET /toolbox/box/files/info":
			fmt.Fprint(w, `{"isDir":true}`)
		case "GET /toolbox/box/files/download":
			if !strings.HasPrefix(path, "/tmp/.vmpal-") {
				t.Error(path)
			}
			if err := Pack(w, src, "result"); err != nil {
				t.Error(err)
			}
		case "DELETE /toolbox/box/files":
			if !strings.HasPrefix(path, "/tmp/.vmpal-") {
				t.Error(path)
			}
			cleanups.Add(1)
			w.WriteHeader(204)
		default:
			t.Errorf("unexpected request %s", r.URL)
			w.WriteHeader(400)
		}
	}))
	defer srv.Close()
	box := (&Client{URL: srv.URL, Key: "client", keyed: true}).sandbox("box", false)
	if err := box.Upload(t.Context(), src, "result"); err != nil {
		t.Fatal(err)
	}
	dest := filepath.Join(t.TempDir(), "new")
	if err := box.Download(t.Context(), "result", dest); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(filepath.Join(dest, "file"))
	if err != nil || string(data) != "content" || cleanups.Load() != 2 || commands.Load() != 2 {
		t.Fatalf("download: %q, %v, cleanups=%d, commands=%d", data, err, cleanups.Load(), commands.Load())
	}
}

func TestSandboxUserAcrossEndpoints(t *testing.T) {
	const native = `{"id":"box","state":"ready","user":{"uid":0,"gid":100},"platform":"linux/amd64"}`
	const keyed = `{"id":"box","status":"running","user":"builder","image":{"name":"alpine"}}`
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.Method + " " + r.URL.Path {
		case "GET /v1/sandboxes":
			fmt.Fprint(w, "["+native+"]")
		case "GET /sandboxes":
			fmt.Fprint(w, `{"sandboxes":[`+keyed+`]}`)
		case "POST /v1/sandboxes", "GET /v1/sandboxes/box":
			fmt.Fprint(w, native)
		case "POST /sandboxes", "GET /sandboxes/box":
			fmt.Fprint(w, keyed)
		default:
			t.Errorf("unexpected request %s %s", r.Method, r.URL.Path)
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()
	for _, tc := range []struct{ suffix, user string }{{"/v1", "0:100"}, {"", "builder"}} {
		c := Client{URL: srv.URL + tc.suffix, Key: "client"}
		box, err := c.Create(t.Context(), "alpine", &CreateOptions{Keep: true})
		if err != nil {
			t.Fatal(err)
		}
		connected, err := c.Connect(t.Context(), box.ID)
		if err != nil {
			t.Fatal(err)
		}
		info, err := connected.Info(t.Context())
		if err != nil || info.User != tc.user || info.State != "ready" {
			t.Fatalf("unexpected sandbox info: %#v, %v", info, err)
		}
		items, err := c.List(t.Context())
		if err != nil || len(items) != 1 || items[0].User != tc.user {
			t.Fatalf("unexpected list: %#v, %v", items, err)
		}
	}
}
