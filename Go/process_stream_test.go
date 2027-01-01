package vmpal

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

const testLogFrame = "event: log\r\nid: 6\r\ndata: {\"cursor\":\"6\",\"channel\":\"stdout\",\r\ndata: \"data\":\"AP8=\",\"timestamp\":1234}\r\n\r\n"

func TestProcessLogStream(t *testing.T) {
	for _, prefix := range []string{"", "/v1/sandbox"} {
		t.Run("prefix"+prefix, func(t *testing.T) {
			var requests atomic.Int32
			received := make(chan struct{})
			box := interpreterTestBox(t, prefix, func(w http.ResponseWriter, r *http.Request) {
				q := r.URL.Query()
				if r.Method != "GET" || r.URL.Path != prefix+"/toolbox/box/processes/p/logs" ||
					q.Get("encoding") != "base64" || q.Get("follow") != "true" {
					t.Errorf("unexpected request %s %s", r.Method, r.URL)
				}
				w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
				if requests.Add(1) == 1 {
					if q.Get("cursor") != "2" {
						t.Errorf("bad initial cursor %s", q.Get("cursor"))
					}
					fmt.Fprint(w, ": heartbeat\n\nevent: warning\nid: 5\ndata: {\"cursor\":\"5\",\"message\":\"expired\"}\n\n", testLogFrame)
					w.(http.Flusher).Flush()
					select {
					case <-received:
					case <-time.After(3 * time.Second):
						t.Error("stream did not deliver live output")
					}
					fmt.Fprint(w, "event: log\nid: 7\ndata: {")
					return
				}
				if q.Get("cursor") != "6" {
					t.Errorf("bad resume cursor %s", q.Get("cursor"))
				}
				fmt.Fprint(w, testLogFrame, "event: log\nid: 7\ndata: {\"cursor\":\"7\",\"channel\":\"stderr\",\"data\":\"", strings.Repeat("a", 87000), "\",\"timestamp\":1245}\n\n")
				fmt.Fprint(w, "event: state\nid: 7\ndata: {\"cursor\":\"7\",\"id\":\"p\",\"kind\":\"exec\",\"state\":\"terminal\",\"exitCode\":0}\n\nevent: eof\nid: 7\ndata: {\"cursor\":\"7\"}\n\n")
			})
			p, err := box.Process().Connect("p")
			if err != nil {
				t.Fatal(err)
			}
			var events []ProcessLogEvent
			for event, err := range p.StreamLogs(t.Context(), &ProcessLogOptions{Cursor: "2", Encoding: "base64"}) {
				if err != nil {
					t.Fatal(err)
				}
				events = append(events, event)
				if len(events) == 2 {
					close(received)
				}
			}
			if requests.Load() != 2 || len(events) != 5 || events[0].Message != "expired" || events[1].Frame.Data != "AP8=" ||
				events[2].Frame.Channel != "stderr" || len(events[2].Frame.Data) != 87000 ||
				*events[3].State.ExitCode != 0 || events[4].Type != "eof" || events[4].Cursor != "7" {
				t.Fatalf("unexpected events %+v", events)
			}
		})
	}
}

func TestProcessLogStreamStop(t *testing.T) {
	for _, cancelRead := range []bool{false, true} {
		closed := make(chan struct{})
		box := interpreterTestBox(t, "", func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprint(w, testLogFrame)
			w.(http.Flusher).Flush()
			select {
			case <-r.Context().Done():
				close(closed)
			case <-time.After(3 * time.Second):
				t.Error("connection not closed")
			}
		})
		ctx, cancel := context.WithCancel(t.Context())
		defer cancel()
		p, _ := box.Process().Connect("p")
		for event, err := range p.StreamLogs(ctx, nil) {
			if err != nil {
				if !cancelRead || !errors.Is(err, context.Canceled) {
					t.Fatal(err)
				}
				break
			}
			if event.Type != "warning" || event.Cursor != "5" {
				t.Fatal(event)
			}
			if !cancelRead {
				break
			}
			cancel()
		}
		select {
		case <-closed:
		case <-time.After(2 * time.Second):
			t.Fatal("reader did not disconnect")
		}
	}
}

func TestProcessLogStreamFailure(t *testing.T) {
	for _, tc := range []struct {
		status   int
		body     string
		attempts int32
	}{
		{200, "event: error\ndata: {\"message\":\"denied\"}\n\n", 1},
		{200, "event: log\nid: 1\ndata: invalid\n\n", 1},
		{200, ": heartbeat\n\n", 3},
		{503, "", 3},
		{401, "", 1},
	} {
		var attempts atomic.Int32
		box := interpreterTestBox(t, "", func(w http.ResponseWriter, r *http.Request) {
			attempts.Add(1)
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(tc.status)
			fmt.Fprint(w, tc.body)
		})
		p, _ := box.Process().Connect("p")
		var failure error
		for _, err := range p.StreamLogs(t.Context(), nil) {
			failure = err
		}
		if failure == nil || attempts.Load() != tc.attempts {
			t.Fatalf("unexpected result for %+v: %v after %d attempts", tc, failure, attempts.Load())
		}
	}
}
