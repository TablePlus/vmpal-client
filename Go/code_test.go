package vmpal

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"sync/atomic"
	"testing"
	"time"
)

func TestRunCodeSession(t *testing.T) {
	const session = `{"id":"ctx_a","kernel":"typescript","active":true,"kernelProcessId":"k1","processIds":[],"cwd":"/workspace/src"}`
	box := interpreterTestBox(t, "", func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		if r.Method == "POST" {
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				t.Error(err)
			}
		}
		switch r.Method + " " + r.URL.Path {
		case "POST /toolbox/box/sessions":
			if body["kernel"] != "typescript" || body["cwd"] != "/workspace/src" || fmt.Sprint(body["env"]) != "map[A:1]" {
				t.Error(body)
			}
			fmt.Fprint(w, session)
		case "GET /toolbox/box/sessions":
			fmt.Fprint(w, `{"items":[`+session+`]}`)
		case "DELETE /toolbox/box/sessions/ctx_a":
			w.WriteHeader(204)
		case "POST /toolbox/box/processes":
			if body["kind"] != "code" || body["sessionId"] != "ctx_a" || body["code"] != "1+1" || body["timeoutMs"] != float64(1500) ||
				body["language"] != nil || body["cwd"] != nil {
				t.Errorf("invalid code submission: %v", body)
			}
			fmt.Fprint(w, `{"id":"p","sessionId":"ctx_a"}`)
		case "GET /toolbox/box/processes/p/logs":
			switch r.URL.Query().Get("cursor") {
			case "0":
				fmt.Fprint(w, `{"frames":[{"channel":"stdout","data":"a"},{"channel":"display","data":"{\"data\":{\"image/png\":\"YWJj\"}}"}],"nextCursor":"2","eof":false}`)
			case "2":
				fmt.Fprint(w, `{"frames":[{"channel":"stderr","data":"warning"},{"channel":"stdout","data":"b"},{"channel":"execute_result","data":"{\"data\":{\"text/plain\":\"2\",\"application/json\":{\"value\":2}}}"}],"nextCursor":"5","eof":true}`)
			default:
				t.Error("bad cursor")
				w.WriteHeader(400)
			}
		case "GET /toolbox/box/processes/p":
			fmt.Fprint(w, `{"id":"p","state":"terminal","exitCode":0,"reason":"exited"}`)
		default:
			t.Errorf("unexpected %s", r.URL)
			w.WriteHeader(400)
		}
	})
	ctx := t.Context()
	active, err := box.CreateCodeSession(ctx, &CodeSessionOptions{Language: "typescript", Cwd: "src", Env: map[string]string{"A": "1"}})
	if err != nil || active.KernelProcessID != "k1" {
		t.Fatalf("session: %v %v", active, err)
	}
	if list, err := box.ListCodeSessions(ctx); err != nil || len(list) != 1 || list[0].ID != active.ID {
		t.Fatalf("list: %v %v", list, err)
	}
	got, err := box.RunCode(ctx, "1+1", &CodeOptions{SessionID: active.ID, Timeout: 1500 * time.Millisecond})
	if err != nil || !got.OK || got.SessionID != active.ID || got.Stdout != "ab" || got.Stderr != "warning" || got.Truncated ||
		len(got.Outputs) != 2 || got.Outputs[0].Channel != "display" || got.Outputs[0].Data["image/png"] != "YWJj" ||
		got.Outputs[1].Data["text/plain"] != "2" || fmt.Sprint(got.Outputs[1].Data["application/json"]) != "map[value:2]" {
		t.Fatalf("code result: %+v %v", got, err)
	}
	if err := box.DeleteCodeSession(ctx, active.ID); err != nil {
		t.Fatal(err)
	}
}

func TestRunCodeError(t *testing.T) {
	box := interpreterTestBox(t, "/v1/sandbox", func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/v1/sandbox/toolbox/box/processes":
			var body map[string]any
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body["language"] != "python" {
				t.Error(body, err)
			}
			fmt.Fprint(w, `{"id":"p","sessionId":"code-python"}`)
		case "/v1/sandbox/toolbox/box/processes/p/logs":
			fmt.Fprint(w, `{"frames":[{"channel":"error","data":"{\"ename\":\"ZeroDivisionError\",\"evalue\":\"oops\",\"traceback\":[\"line 1\"]}"}],"nextCursor":"9","eof":true,"truncatedHead":true}`)
		case "/v1/sandbox/toolbox/box/processes/p":
			fmt.Fprint(w, `{"state":"terminal","exitCode":1,"reason":"exited"}`)
		default:
			t.Error(r.URL)
			w.WriteHeader(400)
		}
	})
	got, err := box.RunCode(t.Context(), "1/0", nil)
	if err != nil || got.OK || !got.Truncated || got.SessionID != "code-python" || len(got.Errors) != 1 || got.Errors[0].EName != "ZeroDivisionError" ||
		got.Errors[0].EValue != "oops" || len(got.Errors[0].Traceback) != 1 {
		t.Fatalf("execution exception: %+v %v", got, err)
	}
}

func TestRunCodeInterrupted(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	var interrupted atomic.Bool
	box := interpreterTestBox(t, "", func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/toolbox/box/processes":
			fmt.Fprint(w, `{"id":"p","sessionId":"code-python"}`)
		case "/toolbox/box/processes/p/logs":
			cancel()
			<-r.Context().Done()
		case "/toolbox/box/processes/p/signals":
			var body map[string]string
			interrupted.Store(json.NewDecoder(r.Body).Decode(&body) == nil && body["signal"] == "SIGINT")
			w.WriteHeader(204)
		default:
			t.Error(r.URL)
			w.WriteHeader(400)
		}
	})
	if _, err := box.RunCode(ctx, "while True: pass", nil); !errors.Is(err, context.Canceled) || !interrupted.Load() {
		t.Error("missing run interruption", err)
	}
}

func TestRunCodeRejectUnsupported(t *testing.T) {
	ctx := t.Context()
	for _, box := range []*Sandbox{(&Client{}).sandbox("box", false), (&Client{keyed: true}).sandbox("vm_box", true)} {
		if _, err := box.RunCode(ctx, "1", nil); err == nil {
			t.Error("unsupported box")
		}
	}
	box := (&Client{keyed: true}).sandbox("box", false)
	if err := box.DeleteCodeSession(ctx, ".."); err == nil {
		t.Error("unsafe session path")
	}
	if _, err := box.RunCode(ctx, "1", &CodeOptions{Language: "clojure"}); err == nil {
		t.Error("invalid language")
	}
}
