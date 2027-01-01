package vmpal

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"net/textproto"
	"reflect"
	"strings"
	"testing"
	"time"
)

func newFileTest(t *testing.T, handle http.HandlerFunc) *Sandbox {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer test-only" || !strings.HasPrefix(r.URL.Path, "/v1/sandbox/toolbox/box/") {
			t.Errorf("incorrect target %s", r.URL)
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		r.URL.Path = strings.TrimPrefix(r.URL.Path, "/v1/sandbox/toolbox/box")
		handle(w, r)
	}))
	t.Cleanup(srv.Close)
	client := &Client{URL: srv.URL + "/v1/sandbox", Key: "test-only", keyed: true}
	return client.sandbox("box", false)
}

func TestFileOperations(t *testing.T) {
	box := newFileTest(t, func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query()
		if r.URL.Path != "/files/move" && q.Get("path") != "/workspace/my folder" {
			t.Errorf("wrong path %s", r.URL)
		}
		const file = `{"name":"doc.txt","size":42,"isDir":false,"owner":"1000","permissions":"0644"}`
		switch r.Method + " " + r.URL.Path {
		case "GET /files":
			if q.Get("depth") != "2" {
				t.Error("missing depth")
			}
			fmt.Fprint(w, "["+file+"]")
		case "GET /files/info":
			fmt.Fprint(w, file)
		case "POST /files/folder":
			w.WriteHeader(201)
		case "POST /files/move":
			if q.Get("source") != "/workspace/my folder" || q.Get("destination") != "/tmp/out" {
				t.Error(q)
			}
		case "DELETE /files":
			if q.Get("recursive") != "true" {
				t.Error(q)
			}
			w.WriteHeader(204)
		case "GET /files/find":
			if q.Get("pattern") != "a+b & c" {
				t.Error(q)
			}
			fmt.Fprint(w, `{"items":[{"file":"doc.txt","line":7,"content":"a+b & c"}],"skipped":["none"]}`)
		case "GET /files/search":
			if q.Get("pattern") != "*.txt" {
				t.Error(q)
			}
			fmt.Fprint(w, `{"files":["doc.txt"],"skipped":[]}`)
		default:
			t.Errorf("unexpected call %s", r.URL)
		}
	})
	ctx := t.Context()
	const dir = "my folder"
	if err := box.Mkdir(ctx, dir); err != nil {
		t.Fatal(err)
	}
	info, err := box.Stat(ctx, dir)
	if err != nil || info.Size != 42 || info.Permissions != "0644" {
		t.Fatalf("stat: %v %v", info, err)
	}
	entries, err := box.ListFiles(ctx, dir, 2)
	if err != nil || len(entries) != 1 || entries[0] != *info {
		t.Fatalf("list: %v %v", entries, err)
	}
	matches, err := box.Grep(ctx, dir, "a+b & c")
	if err != nil || len(matches.Items) != 1 || matches.Items[0].Line != 7 || len(matches.Skipped) != 1 {
		t.Fatalf("grep: %v %v", matches, err)
	}
	result, err := box.Glob(ctx, dir, "*.txt")
	if err != nil || len(result.Files) != 1 {
		t.Fatalf("glob: %v %v", result, err)
	}
	if err := box.Move(ctx, dir, "/tmp/out"); err != nil {
		t.Fatal(err)
	}
	if err := box.Remove(ctx, dir, true); err != nil {
		t.Fatal(err)
	}
}

func TestFileBatch(t *testing.T) {
	data := []byte{0xff, 0, 1, 2, 10}
	box := newFileTest(t, func(w http.ResponseWriter, r *http.Request) {
		switch r.Method + " " + r.URL.Path {
		case "POST /files/bulk-upload":
			if r.URL.Query().Get("atomic") != "true" {
				t.Error("not atomic")
			}
			reader, err := r.MultipartReader()
			if err != nil {
				t.Error(err)
				return
			}
			for i, expected := range [][]byte{[]byte("/workspace/a/é"), data, []byte("/workspace/b"), {}} {
				part, err := reader.NextPart()
				if err != nil {
					t.Error(err)
					return
				}
				raw, err := io.ReadAll(part)
				field := fmt.Sprintf("files[%d].%s", i/2, []string{"path", "file"}[i%2])
				if err != nil || part.FormName() != field || !bytes.Equal(raw, expected) {
					t.Errorf("part %d: %s, %v", i, part.FormName(), raw)
				}
			}
			if _, err := reader.NextPart(); err != io.EOF {
				t.Error(err)
			}
			fmt.Fprint(w, `{"files":[{"path":"/workspace/a/é","bytes":5}],"errors":["b failed"]}`)
		case "POST /files/bulk-download":
			var body struct{ Paths []string }
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil || !reflect.DeepEqual(body.Paths, []string{"/workspace/a/é", "/workspace/b/é"}) {
				t.Errorf("body %v %v", body, err)
			}
			parts := multipart.NewWriter(w)
			w.Header().Set("Content-Type", parts.FormDataContentType())
			for i, row := range []struct {
				kind string
				data []byte
			}{{"file", data}, {"error", []byte(`{"message":"not found","path":"/workspace/b/é"}`)}} {
				disposition := fmt.Sprintf(`form-data; name="%s"; filename="/workspace/%c/_"; filename*=UTF-8''%%2Fworkspace%%2F%c%%2F%%C3%%A9`, row.kind, 'a'+i, 'a'+i)
				output, err := parts.CreatePart(textproto.MIMEHeader{"Content-Disposition": {disposition}})
				if err != nil {
					t.Error(err)
					return
				}
				_, _ = output.Write(row.data)
			}
			_ = parts.Close()
		default:
			t.Error(r.URL)
		}
	})
	wrote, err := box.WriteMany(t.Context(), map[string][]byte{"b": {}, "a/é": data})
	if err != nil || len(wrote.Files) != 1 || len(wrote.Errors) != 1 {
		t.Fatalf("write: %v %v", wrote, err)
	}
	got, err := box.ReadMany(t.Context(), []string{"a/é", "b/é"})
	if err != nil || !bytes.Equal(got.Files["/workspace/a/é"], data) || got.Errors["/workspace/b/é"] != "not found" {
		t.Fatalf("read: %v %v", got, err)
	}
}

func TestFileWatch(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	box := newFileTest(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/files/watch" || r.URL.Query().Get("recursive") != "true" {
			t.Error(r.URL)
		}
		w.Header().Set("Content-Type", "text/event-stream")
		for _, chunk := range []string{"event: start\ndata: {}\n\n: \n\n", "event: fs\r\ndata: {\"type\":\"write\",", "\"name\":\"dir/é\",\"isDir\":false,\"timestamp\":77}\r\n\r\n", "event: overflow\ndata: {\"dropped\":true}\n\n"} {
			fmt.Fprint(w, chunk)
			w.(http.Flusher).Flush()
		}
		<-r.Context().Done()
	})
	events := make(chan FileEvent, 3)
	watcher, err := box.Watch(ctx, ".", true, func(e FileEvent) { events <- e })
	if err != nil {
		t.Fatal(err)
	}
	defer watcher.Stop()
	for _, want := range []FileEvent{{Type: "write", Name: "dir/é", Timestamp: 77}, {Type: "overflow", Dropped: true}} {
		select {
		case got := <-events:
			if got != want {
				t.Fatalf("event: %+v", got)
			}
		case <-ctx.Done():
			t.Fatal(ctx.Err())
		}
	}
	if err := watcher.Stop(); err != nil {
		t.Fatal(err)
	}
	if err := watcher.Wait(); err != nil {
		t.Fatal(err)
	}
	if err := readFileEvents(ctx, strings.NewReader("event: fs\ndata: broken\n\n"), func(FileEvent) {}); err == nil {
		t.Fatal("accepted invalid event")
	}
}

func TestFileGuards(t *testing.T) {
	ctx := t.Context()
	box := newFileTest(t, func(w http.ResponseWriter, r *http.Request) { t.Error("unexpected request", r.URL) })
	if _, err := box.Stat(ctx, "../secret"); err == nil {
		t.Error("unsafe path")
	}
	if err := box.Remove(ctx, "//", true); err == nil {
		t.Error("removed root")
	}
	if _, err := box.ListFiles(ctx, ".", -1); err == nil {
		t.Error("invalid depth")
	}
	if _, err := box.ReadMany(ctx, []string{"x", "/workspace/x"}); err == nil {
		t.Error("accepted duplicate")
	}
	if _, err := box.WriteMany(ctx, map[string][]byte{"a": make([]byte, maxFileResponse+1)}); err == nil {
		t.Error("oversized batch")
	}
	if _, err := box.client.sandbox("vm_box", true).Grep(ctx, ".", "foo"); err == nil {
		t.Error("allowed clone")
	}
	unavailable := newFileTest(t, func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(403)
		fmt.Fprint(w, `{"message":"denied"}`)
	})
	_, err := unavailable.Glob(ctx, ".", "*.txt")
	var problem *SandboxError
	if !errors.As(err, &problem) || problem.Status != 403 || problem.Message != "denied" {
		t.Error(err)
	}
	invalid := newFileTest(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "multipart/form-data; boundary=test")
		fmt.Fprint(w, "--test--\r\n")
	})
	if _, err := invalid.ReadMany(ctx, []string{"x"}); err == nil {
		t.Error("accepted missing path")
	}
}
