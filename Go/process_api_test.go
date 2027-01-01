package vmpal

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

const processTestPage = `{"frames":[{"cursor":"6","channel":"stdout","data":"hello","timestamp":1234}],"nextCursor":"6","firstAvailableCursor":"5","eof":true}`
const processTestInfo = `{"id":"p","kind":"exec","state":"terminal","tag":"build","reason":"exited","exitCode":0}`

func TestProcessLifecycle(t *testing.T) {
	for _, prefix := range []string{"", "/v1/sandbox"} {
		t.Run("prefix"+prefix, func(t *testing.T) {
			var writes, reads, deletes atomic.Int32
			box := interpreterTestBox(t, prefix, func(w http.ResponseWriter, r *http.Request) {
				var body map[string]any
				if r.Method == "POST" {
					if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
						t.Error(err)
					}
				}
				q := r.URL.Query()
				switch r.Method + strings.TrimPrefix(r.URL.Path, prefix+"/toolbox/box/processes") {
				case "POST":
					if fmt.Sprint(body["argv"]) != "[cat]" || body["stdin"] != "open" || body["tag"] != "build" || body["cwd"] != "/workspace/app" || body["timeoutMs"] != float64(1500) {
						t.Errorf("start: %v", body)
					}
					fmt.Fprint(w, `{"id":"p"}`)
				case "POST/p/stdin":
					if writes.Add(1) == 1 {
						if body["data"] != "AP8=" || body["encoding"] != "base64" {
							t.Errorf("input: %v", body)
						}
					} else if body["eof"] != true {
						t.Errorf("EOF: %v", body)
					}
					w.WriteHeader(204)
				case "GET":
					if q.Get("tag") != "build" || q.Get("sessionId") != "s" || q.Get("pid") != "43" {
						t.Errorf("filters: %v", q)
					}
					fmt.Fprintf(w, `{"items":[%s]}`, processTestInfo)
				case "GET/p":
					fmt.Fprint(w, processTestInfo)
				case "GET/p/logs":
					switch reads.Add(1) {
					case 1:
						if q.Get("cursor") != "3" || q.Get("limit") != "1" {
							t.Errorf("cursor: %v", q)
						}
						w.WriteHeader(409)
					case 2:
						if q.Get("cursor") != "0" || q.Get("limit") != "1" {
							t.Errorf("resume: %v", q)
						}
						fmt.Fprint(w, processTestPage)
					default:
						if q.Get("cursor") != "6" {
							t.Errorf("next: %v", q)
						}
						fmt.Fprint(w, `{"frames":[],"nextCursor":"6","eof":false}`)
					}
				case "POST/p/signals":
					if body["signal"] != "TERM" || body["escalateAfterMs"] != float64(1500) || body["escalateTo"] != "KILL" {
						t.Errorf("kill: %v", body)
					}
					w.WriteHeader(204)
				case "POST:kill":
					if body["tag"] != "build" || body["timeoutMs"] != float64(1000) {
						t.Errorf("kill all: %v", body)
					}
					fmt.Fprint(w, `{"processIds":["p"]}`)
				case "DELETE/p":
					deletes.Add(1)
					w.WriteHeader(204)
				default:
					t.Errorf("unknown: %v %v", r.Method, r.URL)
					w.WriteHeader(400)
				}
			})
			ctx := t.Context()
			m := box.Process()
			p, err := m.Start(ctx, []string{"cat"}, &ProcessOptions{Stdin: "open", Tag: "build", Cwd: "app", Timeout: 1500 * time.Millisecond})
			if err != nil {
				t.Fatal(err)
			}
			if err = p.Write(ctx, []byte{0, 255}); err != nil {
				t.Fatal(err)
			}
			if err = p.CloseStdin(ctx); err != nil {
				t.Fatal(err)
			}
			jobs, err := m.List(ctx, &ProcessListOptions{Tag: "build", SessionID: "s", PID: 43})
			if err != nil || len(jobs) != 1 || jobs[0].ID != p.ID {
				t.Fatal(jobs, err)
			}
			info, err := m.Get(ctx, p.ID)
			if err != nil || info.ExitCode == nil || *info.ExitCode != 0 {
				t.Fatal(info, err)
			}
			p, err = m.Connect(p.ID)
			if err != nil {
				t.Fatal(err)
			}
			page, err := p.Logs(ctx, &ProcessLogOptions{Cursor: "3", Limit: 1})
			if err != nil || !page.TruncatedHead || len(page.Frames) != 1 || page.Frames[0].Timestamp != 1234 {
				t.Fatal(page, err)
			}
			empty, err := p.Logs(ctx, &ProcessLogOptions{Cursor: page.NextCursor})
			if err != nil || len(empty.Frames) != 0 || empty.EOF {
				t.Fatal(empty, err)
			}
			if err = p.Kill(ctx, &ProcessKillOptions{Signal: "TERM", EscalateAfter: 1500 * time.Millisecond, EscalateTo: "KILL"}); err != nil {
				t.Fatal(err)
			}
			ids, err := m.KillAll(ctx, "build", &ProcessKillAllOptions{Timeout: time.Second})
			if err != nil || fmt.Sprint(ids) != "[p]" {
				t.Fatal(ids, err)
			}
			if err = p.Delete(ctx); err != nil {
				t.Fatal(err)
			}
			if writes.Load() != 2 || reads.Load() != 3 || deletes.Load() != 1 {
				t.Error("unexpected request count")
			}
		})
	}
}

func TestShellSessionReconnect(t *testing.T) {
	var launches atomic.Int32
	box := interpreterTestBox(t, "", func(w http.ResponseWriter, r *http.Request) {
		switch r.Method + strings.TrimPrefix(r.URL.Path, "/toolbox/box/processes") {
		case "POST":
			var body map[string]any
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				t.Error(err)
			}
			if launches.Add(1) == 1 {
				if body["kind"] != "session" || body["cwd"] != "/workspace/app" {
					t.Errorf("session: %v", body)
				}
				fmt.Fprint(w, `{"id":"s"}`)
				return
			}
			if body["kind"] != "exec" || body["sessionId"] != "s" || body["shellCommand"] != `printf "$HELLO"` || body["stdin"] != "closed" {
				t.Errorf("command: %v", body)
			}
			for _, key := range []string{"cwd", "env", "user"} {
				if _, ok := body[key]; ok {
					t.Errorf("session command included %s", key)
				}
			}
			fmt.Fprint(w, processTestInfo)
		case "GET/p/logs":
			fmt.Fprint(w, processTestPage)
		case "GET/p":
			fmt.Fprint(w, processTestInfo)
		case "GET/s":
			fmt.Fprint(w, `{"id":"s","kind":"session","state":"running"}`)
		case "DELETE/s":
			w.WriteHeader(204)
		default:
			w.WriteHeader(400)
		}
	})
	ctx := t.Context()
	shell, err := box.Process().CreateSession(ctx, &ShellSessionOptions{Cwd: "app", Env: map[string]string{"HELLO": "hello"}})
	if err != nil {
		t.Fatal(err)
	}
	shell, err = box.Process().ConnectSession(shell.ID)
	if err != nil {
		t.Fatal(err)
	}
	result, err := shell.Run(ctx, `printf "$HELLO"`, nil)
	if err != nil || !result.OK || result.Stdout != "hello" || launches.Load() != 2 {
		t.Fatal(result, err)
	}
	if info, err := shell.Get(ctx); err != nil || info.Kind != "session" {
		t.Fatal(info, err)
	}
	if err = shell.Delete(ctx); err != nil {
		t.Fatal(err)
	}
}

func TestShellSessionByID(t *testing.T) {
	for _, prefix := range []string{"", "/v1/sandbox"} {
		var deleted atomic.Int32
		box := interpreterTestBox(t, prefix, func(w http.ResponseWriter, r *http.Request) {
			switch r.Method + strings.TrimPrefix(r.URL.Path, prefix+"/toolbox/box/processes") {
			case "GET/s":
				fmt.Fprint(w, `{"id":"s","kind":"session","state":"running"}`)
			case "GET/p":
				fmt.Fprint(w, processTestInfo)
			case "DELETE/s":
				deleted.Add(1)
				w.WriteHeader(204)
			default:
				t.Error("unexpected request", r.Method, r.URL)
				w.WriteHeader(400)
			}
		})
		ctx, m := t.Context(), box.Process()
		shell, err := m.ConnectSession("s")
		if err != nil {
			t.Fatal(err)
		}
		if info, err := shell.Get(ctx); err != nil || info.State != "running" {
			t.Fatal(info, err)
		}
		if err := shell.Delete(ctx); err != nil || deleted.Load() != 1 {
			t.Error("delete session", err)
		}
		if _, err := m.ConnectSession("../x"); err == nil {
			t.Fatal("expected invalid session ID")
		}
		other, err := m.ConnectSession("p")
		if err != nil {
			t.Fatal(err)
		}
		if _, err := other.Get(ctx); err == nil {
			t.Fatal("expected invalid session")
		}
		if err := other.Delete(ctx); err == nil || deleted.Load() != 1 {
			t.Fatal("expected delete rejection")
		}
	}
}

func TestTerminalReconnect(t *testing.T) {
	const tty = `{"id":"t","kind":"pty","state":"running","terminal":{"cols":80,"rows":24}}`
	box := interpreterTestBox(t, "", func(w http.ResponseWriter, r *http.Request) {
		switch r.Method + strings.TrimPrefix(r.URL.Path, "/toolbox/box/processes") {
		case "GET":
			if r.URL.Query().Get("kind") != "pty" {
				t.Error("missing PTY filter")
			}
			fmt.Fprintf(w, `{"items":[%s]}`, tty)
		case "GET/t":
			fmt.Fprint(w, tty)
		case "GET/p":
			fmt.Fprint(w, processTestInfo)
		case "GET/t/logs":
			if r.URL.Query().Get("cursor") != "3" || r.URL.Query().Get("encoding") != "base64" {
				t.Error("wrong cursor or encoding")
			}
			fmt.Fprint(w, `{"frames":[{"channel":"pty","data":"AP8="}],"nextCursor":"4","eof":false}`)
		case "DELETE/t":
			w.WriteHeader(204)
		default:
			t.Errorf("unexpected: %s %v", r.Method, r.URL)
			w.WriteHeader(400)
		}
	})
	ctx := t.Context()
	terms, err := box.PTY().List(ctx)
	if err != nil || len(terms) != 1 || terms[0].Terminal == nil || terms[0].Terminal.Cols != 80 {
		t.Fatal(terms, err)
	}
	term, err := box.PTY().Connect(ctx, terms[0].ID, "3")
	if err != nil {
		t.Fatal(err)
	}
	chunk, err := term.Read(ctx)
	if err != nil || chunk.NextCursor != "4" || string(chunk.Data) != "\x00\xff" {
		t.Fatal(chunk, err)
	}
	if err = box.PTY().Delete(ctx, term.ID); err != nil {
		t.Fatal(err)
	}
	if err = box.PTY().Delete(ctx, "p"); err == nil {
		t.Fatal("deleted a non-PTY record")
	}
}

func TestProcessValidation(t *testing.T) {
	ctx := t.Context()
	native := &Sandbox{}
	if _, err := native.Process().List(ctx, nil); err == nil {
		t.Fatal("accepted native sandbox")
	}
	box := &Sandbox{toolbox: "/toolbox/box"}
	if _, err := box.Process().Connect("../p"); err == nil {
		t.Fatal("accepted invalid process ID")
	}
	if _, err := box.Process().KillAll(ctx, "", nil); err == nil {
		t.Fatal("accepted empty tag")
	}
	if _, err := box.Process().Start(ctx, []string{"cat"}, &ProcessOptions{Stdin: "data"}); err == nil {
		t.Fatal("accepted malformed stdin")
	}
	if _, err := box.PTY().Connect(ctx, "p", "-1"); err == nil {
		t.Fatal("accepted invalid cursor")
	}
}
