package vmpal

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func commandBox(t *testing.T, handler http.HandlerFunc) *Sandbox {
	t.Helper()
	server := httptest.NewServer(handler)
	t.Cleanup(server.Close)
	return &Sandbox{client: &Client{URL: server.URL + "/v1", Key: "test"}, ID: "box"}
}

func TestExecRetry(t *testing.T) {
	first := make(chan string, 1)
	var calls atomic.Int32
	box := commandBox(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" || r.URL.RequestURI() != "/v1/sandboxes/box/exec?wait=25" {
			t.Errorf("exec request %s %s", r.Method, r.URL)
		}
		data, _ := io.ReadAll(r.Body)
		switch calls.Add(1) {
		case 1:
			first <- string(data)
			// The engine accepted the job, but its response never arrived.
			panic(http.ErrAbortHandler)
		case 2:
			if string(data) != <-first {
				t.Error("retried with different arguments or idempotency key")
			}
			var body map[string]any
			if err := json.Unmarshal(data, &body); err != nil {
				t.Error(err)
			}
			key, _ := body["idempotencyKey"].(string)
			if key == "" || len(key) > 128 {
				t.Error("bad idempotency key")
			}
			delete(body, "idempotencyKey")
			expected := map[string]any{
				"command": []any{"printf", "%s", "a b", "$HOME"},
				"cwd":     "/tmp", "env": map[string]any{"KEY": "café"}, "stdin": "contents", "user": "nobody",
				"timeoutSeconds": float64(12), "outputLimit": float64(1024),
			}
			if !reflect.DeepEqual(body, expected) {
				t.Errorf("wrong command body %#v", body)
			}
			w.WriteHeader(201)
			io.WriteString(w, `{"jobId":"job","state":"succeeded","stdout":"once","exitCode":0,"durationSeconds":0.125}`)
		default:
			t.Error("unexpected extra request")
		}
	})
	opts := &ExecOptions{Cwd: "/tmp", Env: map[string]string{"KEY": "café"}, Stdin: "contents", User: "nobody", TimeoutSeconds: 12, OutputLimit: 1024, Check: true}
	result, err := box.Exec(context.Background(), []string{"printf", "%s", "a b", "$HOME"}, opts)
	if err != nil || calls.Load() != 2 || !result.OK || result.ExitCode == nil || *result.ExitCode != 0 || result.Stdout != "once" || result.Seconds != 0.125 {
		t.Fatalf("exec got %+v, %v", result, err)
	}
}

func TestExecStreamingAndCheck(t *testing.T) {
	var calls atomic.Int32
	box := commandBox(t, func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query()
		switch calls.Add(1) {
		case 1:
			if r.Method != "POST" || q.Has("wait") {
				t.Errorf("streaming should start immediately, got %s %s", r.Method, r.URL)
			}
			var req struct{ TimeoutSeconds int }
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.TimeoutSeconds != 600 {
				t.Errorf("timeout %d, %v", req.TimeoutSeconds, err)
			}
			io.WriteString(w, `{"jobId":"job","state":"starting","stdout":"é","stdoutOffset":2}`)
		case 2:
			if r.Method != "GET" || r.URL.Path != "/v1/sandboxes/box/exec/job" || q.Get("wait") != "25" || q.Get("stdout") != "2" || q.Get("stderr") != "0" {
				t.Errorf("poll %s %s", r.Method, r.URL)
			}
			io.WriteString(w, `{"jobId":"job","state":"running","stderr":"why","stderrOffset":8,"stderrSkipped":5}`)
		case 3:
			if q.Get("stdout") != "2" || q.Get("stderr") != "8" {
				t.Errorf("offsets on next poll %s", r.URL)
			}
			io.WriteString(w, `{"jobId":"job","state":"failed","stdout":"!","stderr":"?","exitCode":7}`)
		default:
			t.Error("unexpected request after completion")
		}
	})
	var chunks []string
	opts := &ExecOptions{
		OnStdout: func(s string) { chunks = append(chunks, "out "+s) },
		OnStderr: func(s string) { chunks = append(chunks, "err "+s) },
		Check:    true,
	}
	result, err := box.Exec(context.Background(), []string{"example"}, opts)
	var failed *CommandFailed
	if !errors.As(err, &failed) || failed.Result != result || err.Error() != "example: exit status 7\nwhy?" {
		t.Fatalf("error = %v", err)
	}
	if result.OK || !result.Truncated || result.Stdout != "é!" || result.Stderr != "why?" || result.State != "failed" {
		t.Fatalf("result %+v", result)
	}
	if !reflect.DeepEqual(chunks, []string{"out é", "err why", "out !", "err ?"}) {
		t.Fatalf("output callbacks %q", chunks)
	}
}

func TestCommandResumeWait(t *testing.T) {
	var calls atomic.Int32
	box := commandBox(t, func(w http.ResponseWriter, r *http.Request) {
		switch calls.Add(1) {
		case 1:
			io.WriteString(w, `{"jobId":"job","state":"running","stdout":"begin","stdoutOffset":5}`)
		case 2:
			if r.Method != "GET" || r.URL.Query().Get("stdout") != "5" {
				t.Errorf("expected a poll from offset 5, got %s %s", r.Method, r.URL)
			}
			io.WriteString(w, `{"jobId":"job","state":"timedOut","reason":"Time limit reached"}`)
		default:
			t.Error("waiting again or cancelling a completed command sent another request")
		}
	})
	cmd, err := box.Start(t.Context(), []string{"sleep", "60"}, nil)
	if err != nil {
		t.Fatal(err)
	}
	short, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := cmd.Wait(short); !errors.Is(err, context.Canceled) {
		t.Fatalf("interrupted wait returned %v", err)
	}
	result, err := cmd.Wait(t.Context())
	if err != nil || result.State != "timedOut" || result.OK || result.Stdout != "begin" || result.Reason != "Time limit reached" {
		t.Fatalf("resumed wait returned %+v %v", result, err)
	}
	if got, err := cmd.Cancel(t.Context()); err != nil || got != result {
		t.Fatalf("cancel after completion returned %+v %v", got, err)
	}
}

func TestCommandCancelWhileWaiting(t *testing.T) {
	waiting, stop := make(chan struct{}), make(chan struct{})
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	box := commandBox(t, func(w http.ResponseWriter, r *http.Request) {
		switch r.Method + " " + r.URL.Path {
		case "POST /v1/sandboxes/box/exec":
			if r.URL.RawQuery != "" {
				t.Errorf("Start should not wait, got %s", r.URL)
			}
			io.WriteString(w, `{"jobId":"job","state":"starting"}`)
		case "GET /v1/sandboxes/box/exec/job":
			if !r.URL.Query().Has("wait") {
				io.WriteString(w, `{"jobId":"job","state":"running","stdout":"started","stdoutOffset":7}`)
				return
			}
			if r.URL.Query().Get("stdout") != "7" {
				t.Errorf("bad offset %s", r.URL)
			}
			close(waiting)
			select {
			case <-stop:
				io.WriteString(w, `{"jobId":"job","state":"cancelled","stdout":"!"}`)
			case <-ctx.Done():
				t.Errorf("cancel never arrived")
			}
		case "POST /v1/sandboxes/box/exec/job/cancel":
			close(stop)
			io.WriteString(w, `{"jobId":"job","state":"running","stdout":"started"}`)
		default:
			t.Errorf("unexpected request %s %s", r.Method, r.URL)
		}
	})
	cmd, err := box.Start(ctx, []string{"sleep", "30"}, nil)
	if err != nil || cmd.ID != "job" {
		t.Fatalf("start %v %v", cmd, err)
	}
	if live, err := cmd.Running(ctx); err != nil || !live {
		t.Fatalf("running %v, %v", live, err)
	}
	done := make(chan *Result, 1)
	go func() {
		result, err := cmd.Wait(ctx)
		if err != nil {
			t.Errorf("wait: %v", err)
		}
		done <- result
	}()
	select {
	case <-waiting:
	case <-ctx.Done():
		t.Fatal(ctx.Err())
	}
	if live, err := cmd.Running(ctx); err != nil || !live {
		t.Fatalf("running during wait %v, %v", live, err)
	}
	result, err := cmd.Cancel(ctx)
	if err != nil || result.OK || result.State != "cancelled" || result.Stdout != "started!" || result.ExitCode != nil {
		t.Fatalf("cancel %+v %v", result, err)
	}
	if <-done != result {
		t.Fatal("wait and cancel returned different results")
	}
	if live, err := cmd.Running(ctx); err != nil || live {
		t.Fatalf("running after cancel %v, %v", live, err)
	}
	if again, err := cmd.Wait(ctx); err != nil || again != result {
		t.Fatalf("second wait %+v %v", again, err)
	}
}

func TestExecCancelledContext(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	var stopped atomic.Bool
	box := commandBox(t, func(w http.ResponseWriter, r *http.Request) {
		switch {
		case strings.HasSuffix(r.URL.Path, "/cancel"):
			stopped.Store(true)
			io.WriteString(w, "{}")
		case r.Method == "POST":
			if r.URL.Query().Has("wait") {
				t.Error("cancellable command must return job ID immediately")
			}
			io.WriteString(w, `{"jobId":"job","state":"running"}`)
		case r.Method == "GET":
			cancel()
			<-r.Context().Done()
		}
	})
	_, err := box.Exec(ctx, []string{"sleep", "60"}, nil)
	if !errors.Is(err, context.Canceled) || !stopped.Load() {
		t.Fatalf("exec error %v, cancelled %v", err, stopped.Load())
	}
}
