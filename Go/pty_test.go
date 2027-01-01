package vmpal

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"
)

func interpreterTestBox(t *testing.T, prefix string, handle http.HandlerFunc) *Sandbox {
	t.Helper()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer demo" {
			t.Error("client credentials missing")
			w.WriteHeader(401)
			return
		}
		handle(w, r)
	}))
	t.Cleanup(server.Close)
	client := &Client{URL: server.URL + prefix, Key: "demo", keyed: true}
	return client.sandbox("box", false)
}

func TestPTYInteraction(t *testing.T) {
	var reads, waits atomic.Int32
	box := interpreterTestBox(t, "/v1/sandbox", func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		if r.Method == "POST" {
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				t.Error(err)
			}
		}
		switch r.Method + " " + r.URL.Path {
		case "POST /v1/sandbox/toolbox/box/processes":
			if body["kind"] != "pty" || body["stdin"] != "open" || body["cwd"] != "/workspace/app" || body["timeoutMs"] != float64(1200) ||
				fmt.Sprint(body["terminal"]) != "map[cols:100 rows:24]" || fmt.Sprint(body["argv"]) != "[sh -i]" {
				t.Errorf("invalid launch: %v", body)
			}
			fmt.Fprint(w, `{"id":"p","state":"running"}`)
		case "GET /v1/sandbox/toolbox/box/processes/p/logs":
			if r.URL.Query().Get("encoding") != "base64" {
				t.Error("missing binary log encoding")
			}
			switch reads.Add(1) {
			case 1:
				fmt.Fprint(w, `{"frames":[{"channel":"pty","data":"JCA="}],"nextCursor":"1","eof":false}`)
			case 2:
				if r.URL.Query().Get("cursor") != "1" {
					t.Error("cursor lost")
				}
				w.WriteHeader(409)
			case 3:
				if r.URL.Query().Get("cursor") != "0" {
					t.Error("expired cursor was not reset")
				}
				fmt.Fprint(w, `{"frames":[{"channel":"pty","data":"AP8="},{"channel":"pty","data":"Cg=="}],"nextCursor":"5","eof":true,"truncatedHead":true}`)
			default:
				t.Error("read beyond EOF")
				w.WriteHeader(400)
			}
		case "POST /v1/sandbox/toolbox/box/processes/p/stdin":
			if body["data"] != "AP8K" || body["encoding"] != "base64" {
				t.Errorf("invalid input: %v", body)
			}
			w.WriteHeader(204)
		case "POST /v1/sandbox/toolbox/box/processes/p/resize":
			if fmt.Sprint(body) != "map[cols:120 rows:40]" {
				t.Errorf("resize: %v", body)
			}
			w.WriteHeader(204)
		case "POST /v1/sandbox/toolbox/box/processes/p/signals":
			if body["signal"] != "SIGKILL" {
				t.Error("missing terminal kill signal")
			}
			w.WriteHeader(204)
		case "GET /v1/sandbox/toolbox/box/processes/p/wait":
			if waits.Add(1) == 1 {
				fmt.Fprint(w, `{"reason":"timed_out","exitCode":null,"signal":null}`)
			} else {
				fmt.Fprint(w, `{"reason":"signaled","exitCode":137,"signal":"SIGKILL"}`)
			}
		case "GET /v1/sandbox/toolbox/box/processes/p":
			fmt.Fprint(w, `{"state":"running"}`)
		default:
			t.Errorf("unexpected request %s", r.URL)
			w.WriteHeader(400)
		}
	})
	ctx := t.Context()
	p, err := box.PTY().Start(ctx, &PTYOptions{Argv: []string{"sh", "-i"}, Cwd: "app", Cols: 100, Timeout: 1200 * time.Millisecond})
	if err != nil {
		t.Fatal(err)
	}
	if chunk, err := p.Read(ctx); err != nil || string(chunk.Data) != "$ " || chunk.Truncated || chunk.EOF {
		t.Fatalf("prompt: %v, %v", chunk, err)
	}
	if err := p.Write(ctx, []byte{0, 255, 10}); err != nil {
		t.Fatal(err)
	}
	if err := p.Resize(ctx, 120, 40); err != nil {
		t.Fatal(err)
	}
	if err := p.Cancel(ctx); err != nil {
		t.Fatal(err)
	}
	if exit, err := p.Wait(ctx); err != nil || exit.Signal != "SIGKILL" || exit.Reason != "signaled" {
		t.Fatalf("wait: %v, %v", exit, err)
	}
	if chunk, err := p.Read(ctx); err != nil || string(chunk.Data) != "\x00\xff\n" || !chunk.Truncated || !chunk.EOF {
		t.Fatalf("final output: %v, %v", chunk, err)
	}
	if chunk, err := p.Read(ctx); err != nil || !chunk.EOF || len(chunk.Data) > 0 {
		t.Fatal("EOF should be stable")
	}
}

func TestPTYRejectUnsupportedAndInvalid(t *testing.T) {
	ctx := t.Context()
	for _, box := range []*Sandbox{(&Client{}).sandbox("box", false), (&Client{keyed: true}).sandbox("vm_box", true)} {
		if _, err := box.PTY().Start(ctx, nil); err == nil {
			t.Error("accepted unsupported sandbox")
		}
	}
	box := (&Client{keyed: true}).sandbox("box", false)
	for _, options := range []PTYOptions{{Rows: -1}, {Cols: 65536}, {Timeout: -1}, {Cwd: "../oops"}} {
		if _, err := box.PTY().Start(ctx, &options); err == nil {
			t.Error("accepted invalid options")
		}
	}
}

func TestPTYCancelRead(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	box := interpreterTestBox(t, "", func(w http.ResponseWriter, r *http.Request) {
		if r.Method == "POST" {
			fmt.Fprint(w, `{"id":"p"}`)
		} else {
			cancel()
			<-r.Context().Done()
		}
	})
	p, err := box.PTY().Start(ctx, nil)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := p.Read(ctx); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}
