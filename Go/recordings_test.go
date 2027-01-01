package vmpal

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
)

const testRecordingID = "6690282d-ca8d-49aa-a0ea-b07855c419bb"
const testRecordingMP4 = "\x00\x00\x00\x18ftypmp42\x00\xff"

func TestRecordings(t *testing.T) {
	const base = "/sandboxes/vm_box/recordings"
	const path = base + "/" + testRecordingID
	const fields = `"id":"` + testRecordingID + `","fps":4,"startedAt":"2026-01-01T01:02:03Z"`
	const active = `{` + fields + `,"state":"recording","bytes":0,"durationMs":0}`
	const ready = `{` + fields + `,"state":"ready","bytes":14,"durationMs":700}`
	for name, prefix := range map[string]string{"native": "/v1", "local": "", "Fleet": "/v1/sandbox"} {
		t.Run(name, func(t *testing.T) {
			var stopped atomic.Bool
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if !strings.HasPrefix(r.URL.Path, prefix+"/") || r.Header.Get("Authorization") != "Bearer test" {
					t.Error("wrong endpoint or credential")
					w.WriteHeader(401)
					return
				}
				switch r.Method + " " + strings.TrimPrefix(r.URL.Path, prefix) {
				case "GET /sandboxes/vm_box":
					fmt.Fprint(w, `{"id":"vm_box","class":"vm","state":"ready"}`)
				case "POST " + base + "/start":
					var body RecordingOptions
					if json.NewDecoder(r.Body).Decode(&body) != nil || body.FPS != 4 || body.MaxSeconds != 30 || body.Cursor == nil || *body.Cursor {
						t.Error("wrong recording options")
					}
					fmt.Fprint(w, active)
				case "GET " + base:
					fmt.Fprint(w, `{"recordings":[`+active+`]}`)
				case "GET " + path:
					fmt.Fprint(w, active)
				case "POST " + path + "/stop":
					var body map[string]any
					if json.NewDecoder(r.Body).Decode(&body) != nil || body == nil || len(body) != 0 {
						t.Error("expected an empty JSON object")
					}
					stopped.Store(true)
					fmt.Fprint(w, ready)
				case "GET " + path + "/download":
					if !stopped.Load() {
						w.WriteHeader(409)
						fmt.Fprint(w, `{"message":"still recording"}`)
						return
					}
					w.Header().Set("Content-Type", "video/mp4")
					fmt.Fprint(w, testRecordingMP4)
				case "DELETE " + path:
					fmt.Fprint(w, `{"ok":true}`)
				default:
					t.Error("unexpected route", r.URL.Path)
					w.WriteHeader(400)
				}
			}))
			defer server.Close()
			client := &Client{URL: server.URL + prefix, Key: "test"}
			ctx := t.Context()
			box, err := client.Connect(ctx, "vm_box")
			if err != nil {
				t.Fatal(err)
			}
			recordings := box.Computer.Recordings()
			cursor := false
			clip, err := recordings.Start(ctx, &RecordingOptions{FPS: 4, MaxSeconds: 30, Cursor: &cursor})
			if err != nil || clip.ID != testRecordingID || clip.State != "recording" {
				t.Fatal(clip, err)
			}
			if list, err := recordings.List(ctx); err != nil || len(list) != 1 || list[0] != *clip {
				t.Fatal(list, err)
			}
			if item, err := recordings.Get(ctx, clip.ID); err != nil || *item != *clip {
				t.Fatal(item, err)
			}
			var failure *SandboxError
			if _, err := recordings.Download(ctx, clip.ID); !errors.As(err, &failure) || failure.Status != 409 {
				t.Fatal("expected 409 before stopping", err)
			}
			for range 2 {
				item, err := recordings.Stop(ctx, clip.ID)
				if err != nil || item.State != "ready" || item.DurationMS != 700 || item.Bytes != int64(len(testRecordingMP4)) {
					t.Fatal(item, err)
				}
			}
			if video, err := recordings.Download(ctx, clip.ID); err != nil || string(video) != testRecordingMP4 {
				t.Fatal(video, err)
			}
			if err := recordings.Delete(ctx, clip.ID); err != nil {
				t.Fatal(err)
			}
		})
	}
}

func TestRecordingValidationAndNoReplay(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch calls.Add(1) {
		case 1:
			var body map[string]any
			if json.NewDecoder(r.Body).Decode(&body) != nil || body == nil || len(body) != 0 {
				t.Error("expected host defaults")
			}
			panic(http.ErrAbortHandler)
		case 2:
			fmt.Fprint(w, `{"id":"0690282d-ca8d-49aa-a0ea-b07855c419bb","fps":5,"startedAt":"2026-01-01T01:02:03Z","state":"recording","bytes":0,"durationMs":0}`)
		case 3:
			w.Header().Set("Content-Type", "video/mp4")
			w.Header().Set("Content-Length", fmt.Sprint(maxRecordingBytes+1))
			w.WriteHeader(200)
		case 4:
			w.Header().Set("Content-Type", "video/mp4")
			fmt.Fprint(w, "bogus")
		default:
			t.Error("unexpected request")
		}
	}))
	defer server.Close()
	client := &Client{URL: server.URL, Key: "test"}
	ctx := t.Context()
	if _, err := client.sandbox("linux", false).Computer.Recordings().List(ctx); err == nil {
		t.Fatal("allowed Linux container")
	}
	recordings := client.sandbox("vm_box", true).Computer.Recordings()
	for _, opts := range []RecordingOptions{{FPS: -1}, {FPS: 13}, {MaxSeconds: -1}, {MaxSeconds: 601}} {
		if _, err := recordings.Start(ctx, &opts); err == nil {
			t.Fatal("accepted invalid options")
		}
	}
	if err := recordings.Delete(ctx, "../id"); err == nil || calls.Load() != 0 {
		t.Fatal("sent invalid request")
	}
	if _, err := recordings.Start(ctx, nil); err == nil || calls.Load() != 1 {
		t.Fatal("replayed start")
	}
	if _, err := recordings.Get(ctx, testRecordingID); !errors.Is(err, errRecording) {
		t.Fatal("unrelated ID", err)
	}
	if _, err := recordings.Download(ctx, testRecordingID); err == nil || !strings.Contains(err.Error(), "32 MiB") {
		t.Fatal("oversize video", err)
	}
	if _, err := recordings.Download(ctx, testRecordingID); !errors.Is(err, errRecording) {
		t.Fatal("invalid video", err)
	}
}
