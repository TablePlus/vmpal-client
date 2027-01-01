package vmpal

import (
	"archive/tar"
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func fileBox(t *testing.T, handler http.HandlerFunc) *Sandbox {
	t.Helper()
	server := httptest.NewServer(handler)
	t.Cleanup(server.Close)
	return &Sandbox{ID: "box", client: &Client{URL: server.URL + "/v1", Key: "local"}}
}

func TestBinaryFile(t *testing.T) {
	const name = "a ?/+日本.bin"
	want := []byte{0xff, 0, 1}
	box := fileBox(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/sandboxes/box/file" || r.URL.Query().Get("path") != name {
			t.Errorf("unexpected file path %s", r.URL)
		}
		switch r.Method {
		case "GET":
			w.Write(want)
		case "PUT":
			b, err := io.ReadAll(r.Body)
			if err != nil || !bytes.Equal(b, want) {
				t.Errorf("written %x, %v", b, err)
			}
		default:
			t.Error(r.Method)
		}
	})
	if err := box.WriteFile(t.Context(), name, want); err != nil {
		t.Fatal(err)
	}
	got, err := box.ReadFile(t.Context(), name)
	if err != nil || !bytes.Equal(got, want) {
		t.Fatalf("read %x, %v", got, err)
	}
}

func TestUploadDestinations(t *testing.T) {
	source := t.TempDir()
	item := filepath.Join(source, "app")
	if err := os.WriteFile(item, []byte("data"), 0600); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct{ source, destination, folder, name string }{
		{source, "", "/workspace", "app"},
		{item, "", "/workspace", "app"},
		{item, "/workspace", "/workspace", "app"},
		{item, "bin/run", "/workspace/bin", "run"},
		{item, "/opt/tools/", "/opt/tools", "app"},
		{item, "/opt/program", "/opt", "program"},
	} {
		box := fileBox(t, func(w http.ResponseWriter, r *http.Request) {
			if r.Method != "PUT" || r.URL.Path != "/v1/sandboxes/box/archive" || r.URL.Query().Get("path") != tc.folder {
				t.Errorf("unexpected upload %s %s", r.Method, r.URL)
			}
			stream := tar.NewReader(r.Body)
			h, err := stream.Next()
			if err != nil || h.Name != tc.name {
				t.Errorf("unexpected entry %v, %v", h, err)
				return
			}
			if b, err := io.ReadAll(stream); err != nil || string(b) != "data" {
				t.Errorf("unexpected file content %q, %v", b, err)
			}
			if _, err := stream.Next(); err != io.EOF {
				t.Errorf("unexpected end %v", err)
			}
		})
		if err := box.Upload(t.Context(), tc.source, tc.destination); err != nil {
			t.Fatal(err)
		}
	}
}

func TestDownloadMerge(t *testing.T) {
	tree := sampleArchive(t, tar.Header{Name: "root/a", Mode: 0600}, tar.Header{Name: "root/sub/b", Mode: 0600})
	extra := sampleArchive(t, tar.Header{Name: "one"}, tar.Header{Name: "two"})
	box := fileBox(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.URL.Path != "/v1/sandboxes/box/archive" {
			t.Errorf("unexpected download %s %s", r.Method, r.URL)
		}
		switch r.URL.Query().Get("path") {
		case "cut":
			w.Header().Set("Content-Length", fmt.Sprint(len(tree)+1))
		case "extra":
			w.Write(extra)
			return
		case "missing":
			w.WriteHeader(404)
			io.WriteString(w, `{"message":"Not found."}`)
			return
		}
		w.Write(tree)
	})
	dir := t.TempDir()
	target := filepath.Join(dir, "target")
	if err := os.MkdirAll(filepath.Join(target, "sub"), 0700); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"a", "sub/keep"} {
		if err := os.WriteFile(filepath.Join(target, name), []byte("old"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	for _, src := range []string{"cut", "extra", "missing"} {
		err := box.Download(t.Context(), src, target)
		var refusal *SandboxError
		if err == nil || (src == "cut" && !strings.Contains(err.Error(), "dropped")) ||
			(src == "missing" && (!errors.As(err, &refusal) || refusal.Status != 404)) {
			t.Fatalf("%s returned %v", src, err)
		}
	}
	if got, err := os.ReadFile(filepath.Join(target, "a")); err != nil || string(got) != "old" {
		t.Fatalf("failed download changed target: %q %v", got, err)
	}
	if err := box.Download(t.Context(), "root", target); err != nil {
		t.Fatal(err)
	}
	for name, want := range map[string]string{"a": "data", "sub/b": "data", "sub/keep": "old"} {
		if got, err := os.ReadFile(filepath.Join(target, name)); err != nil || string(got) != want {
			t.Fatalf("%s after merge: %q %v", name, got, err)
		}
	}
	if files, err := os.ReadDir(dir); err != nil || len(files) != 1 {
		t.Fatalf("staging not cleaned up: %v %v", files, err)
	}
}

func TestDownloadChecksLocalLinksBeforeMoving(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("creating a symlink can require elevated privileges")
	}
	archive := sampleArchive(t, tar.Header{Name: "root/a", Mode: 0600}, tar.Header{Name: "root/z/unsafe", Mode: 0600})
	box := fileBox(t, func(w http.ResponseWriter, r *http.Request) { w.Write(archive) })
	target, outside := t.TempDir(), t.TempDir()
	if err := os.Symlink(outside, filepath.Join(target, "z")); err != nil {
		t.Fatal(err)
	}
	if err := box.Download(t.Context(), "root", target); err == nil || !strings.Contains(err.Error(), "nothing was copied") {
		t.Fatalf("expected conflict, got %v", err)
	}
	for _, p := range []string{filepath.Join(target, "a"), filepath.Join(outside, "unsafe")} {
		if _, err := os.Lstat(p); !os.IsNotExist(err) {
			t.Fatalf("download touched %q: %v", p, err)
		}
	}
}

func TestKeyedSingleFileDefaultUpload(t *testing.T) {
	item := filepath.Join(t.TempDir(), "app + build")
	if err := os.WriteFile(item, []byte("data"), 0600); err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" || r.URL.Query().Get("path") != "/workspace/app + build" {
			t.Errorf("unexpected upload: %s %s", r.Method, r.URL)
		}
		switch r.URL.Path {
		case "/toolbox/box/files/upload":
			stream, _, err := r.FormFile("file")
			if err != nil {
				t.Error(err)
				return
			}
			defer stream.Close()
			if data, err := io.ReadAll(stream); err != nil || string(data) != "data" {
				t.Errorf("upload: %q, %v", data, err)
			}
		case "/toolbox/box/files/permissions":
		default:
			t.Errorf("unexpected upload operation: %s", r.URL)
		}
		w.WriteHeader(204)
	}))
	defer srv.Close()
	box := (&Client{URL: srv.URL, Key: "local", keyed: true}).sandbox("box", false)
	for _, dest := range []string{"", "/workspace", "/workspace/"} {
		if err := box.Upload(t.Context(), item, dest); err != nil {
			t.Fatal(err)
		}
	}
}

func TestTransferProgress(t *testing.T) {
	payload := bytes.Repeat([]byte("payload"), 64<<10)
	t.Run("empty file", func(t *testing.T) {
		testTransferProgress(t, true, false, false, nil)
	})
	for _, keyed := range []bool{false, true} {
		for _, directory := range []bool{false, true} {
			for _, interrupt := range []bool{false, true} {
				t.Run(fmt.Sprintf("keyed=%t/dir=%t/cancel=%t", keyed, directory, interrupt), func(t *testing.T) {
					testTransferProgress(t, keyed, directory, interrupt, payload)
				})
			}
		}
	}
}

func testTransferProgress(t *testing.T, keyed, directory, interrupt bool, data []byte) {
	dir := t.TempDir()
	source, name := filepath.Join(dir, "app"), "app"
	if err := os.WriteFile(source, data, 0600); err != nil {
		t.Fatal(err)
	}
	if directory {
		source, name = dir, ""
	}
	upload, download := data, data
	if !keyed || directory {
		var up, down bytes.Buffer
		if err := Pack(&up, source, name); err != nil {
			t.Fatal(err)
		}
		if err := Pack(&down, source, "root"); err != nil {
			t.Fatal(err)
		}
		upload, download = up.Bytes(), down.Bytes()
	}

	var cleaned atomic.Int32
	handle := func(w http.ResponseWriter, r *http.Request) {
		switch r.Method + " " + r.URL.Path {
		case "GET /toolbox/box/files/info":
			fmt.Fprintf(w, `{"isDir":%t,"permissions":"0600"}`, directory)
		case "GET /toolbox/box/files/download", "GET /v1/sandboxes/box/archive":
			w.Write(download)
		case "POST /toolbox/box/files/upload", "PUT /v1/sandboxes/box/archive":
			if interrupt {
				io.Copy(io.Discard, r.Body)
				return
			}
			var stream io.Reader = r.Body
			if keyed {
				reader, err := r.MultipartReader()
				if err != nil {
					t.Error(err)
					return
				}
				stream, err = reader.NextPart()
				if err != nil {
					t.Error(err)
					return
				}
			}
			if got, err := io.ReadAll(stream); err != nil || !bytes.Equal(got, upload) {
				t.Error("incorrect upload payload", len(got), err)
			}
		case "POST /toolbox/box/files/folder", "POST /toolbox/box/files/permissions":
			if interrupt {
				t.Error("completed upload after cancellation")
			}
		case "POST /toolbox/box/processes":
			fmt.Fprint(w, `{"id":"tar","state":"terminal","reason":"exited","exitCode":0,"logs":{"eof":true}}`)
		case "DELETE /toolbox/box/files":
			if !strings.HasPrefix(r.URL.Query().Get("path"), "/tmp/.vmpal-") {
				t.Error("unexpected cleanup", r.URL)
			}
			cleaned.Add(1)
		default:
			t.Error("unexpected operation", r.Method, r.URL)
			w.WriteHeader(400)
		}
	}
	var box *Sandbox
	if keyed {
		box = interpreterTestBox(t, "", handle)
	} else {
		box = fileBox(t, handle)
	}
	target := filepath.Join(t.TempDir(), "target")
	if interrupt {
		if err := os.WriteFile(target, []byte("original"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	for _, op := range []string{"upload", "download"} {
		ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
		last := int64(-1)
		calls := 0
		opts := TransferOptions{OnProgress: func(n int64) {
			if n <= last {
				t.Error("non-increasing progress", last, n)
			}
			last, calls = n, calls+1
			if interrupt {
				cancel()
			}
		}}
		var err error
		want := len(upload)
		if op == "upload" {
			err = box.Upload(ctx, source, "", opts)
		} else {
			want = len(download)
			err = box.Download(ctx, "remote", target, opts)
		}
		cancel()
		if interrupt {
			if !errors.Is(err, context.Canceled) || calls != 1 || last >= int64(want) {
				t.Fatalf("%s cancellation: calls=%d bytes=%d err=%v", op, calls, last, err)
			}
		} else if err != nil || last != int64(want) || (want == 0 && calls != 1) || (want > 0 && calls < 2) {
			t.Fatalf("%s: calls=%d bytes=%d want=%d err=%v", op, calls, last, want, err)
		}
	}
	if keyed && directory && cleaned.Load() != 2 {
		t.Error("temporary archives were not removed")
	}
	if items, err := os.ReadDir(filepath.Dir(target)); err != nil || len(items) != 1 {
		t.Error("staging directory leaked", err)
	}
	if interrupt {
		data = []byte("original")
	} else if directory {
		target = filepath.Join(target, "app")
	}
	if got, err := os.ReadFile(target); err != nil || !bytes.Equal(got, data) {
		t.Error("unexpected destination content", err)
	}
}

func TestTransferValidation(t *testing.T) {
	box := fileBox(t, func(http.ResponseWriter, *http.Request) { t.Error("unexpected request") })
	target := filepath.Join(t.TempDir(), "new", "target")
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	for _, transfer := range []func(context.Context, string, string, ...TransferOptions) error{box.Upload, box.Download} {
		if err := transfer(ctx, "missing", target); !errors.Is(err, context.Canceled) {
			t.Error("missed pre-canceled transfer", err)
		}
		if err := transfer(t.Context(), "missing", target, TransferOptions{}, TransferOptions{}); err == nil || !strings.Contains(err.Error(), "TransferOptions") {
			t.Error("accepted multiple transfer options", err)
		}
	}
	if _, err := os.Stat(filepath.Dir(target)); !os.IsNotExist(err) {
		t.Fatal("created a directory for an invalid transfer")
	}
}
