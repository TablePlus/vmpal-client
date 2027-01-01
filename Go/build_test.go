package vmpal

import (
	"archive/tar"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
	"unicode/utf8"
)

const testImageID = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
const buildOutput = "{\"aux\":{\"ID\":\"" + testImageID + "\"}}\n"

func buildSocket(t *testing.T, commit string, handler http.HandlerFunc) string {
	t.Helper()
	if runtime.GOOS == "windows" {
		t.Skip("local VMPal builds require a Unix socket")
	}
	dir, err := os.MkdirTemp("", "vp-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	socket := filepath.Join(dir, "build")
	listen, err := net.Listen("unix", socket)
	if err != nil {
		t.Fatal(err)
	}
	type verifiedKey struct{}
	srv := &http.Server{ConnContext: func(ctx context.Context, _ net.Conn) context.Context {
		return context.WithValue(ctx, verifiedKey{}, &atomic.Bool{})
	}, Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		verified := r.Context().Value(verifiedKey{}).(*atomic.Bool)
		for _, k := range []string{"Authorization", "Cookie", "X-Registry-Config", "X-Registry-Auth"} {
			if r.Header.Get(k) != "" {
				t.Error("credentials sent over build socket")
			}
		}
		if r.URL.Path == "/version" {
			if r.Method != "GET" || r.ContentLength != 0 {
				t.Error("unexpected version request")
			}
			verified.Store(true)
			fmt.Fprintf(w, "{\"GitCommit\":%q}", commit)
			return
		}
		if r.URL.Path == "/build" {
			if !verified.Swap(false) || r.Method != "POST" || r.Header.Get("Content-Type") != "application/x-tar" {
				t.Error("unexpected build request")
			}
		}
		handler(w, r)
	})}
	t.Cleanup(func() { srv.Close() })
	go srv.Serve(listen)
	return socket
}

func TestBuildImage(t *testing.T) {
	files := map[string][]byte{"dir/こんにちは.txt": []byte("hello"), "empty": nil, "dir/binary": {0, 1, 255}, strings.Repeat("z", 100): nil}
	dockerfile := "FROM scratch\nCOPY . /src\n"
	socket := buildSocket(t, "vmpal", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/build" || r.URL.RawQuery != "networkmode=none" {
			t.Error("unexpected build route or network")
		}
		data, err := io.ReadAll(r.Body)
		if err != nil {
			t.Error(err)
			return
		}
		reader := tar.NewReader(bytes.NewReader(data))
		seen := map[string]bool{}
		pos := 0
		for {
			h, err := reader.Next()
			if err == io.EOF {
				break
			}
			if err != nil {
				t.Error(err)
				return
			}
			if !bytes.Equal(data[pos+257:pos+263], []byte("ustar\x00")) || h.Mode != 0644 || h.Typeflag != tar.TypeReg || seen[h.Name] || h.PAXRecords != nil {
				t.Error("unexpected archive header")
			}
			seen[h.Name] = true
			pos += 512 + int((h.Size+511)/512)*512
			want, ok := files[h.Name]
			if h.Name == "Dockerfile" {
				want, ok = []byte(dockerfile), true
			}
			got, err := io.ReadAll(reader)
			if err != nil || !ok || !bytes.Equal(got, want) {
				t.Error("incorrect file or unexpected file in archive")
			}
		}
		if len(seen) != len(files)+1 {
			t.Error("incomplete archive")
		}
		fmt.Fprint(w, "{\"stream\":\"step 1\\n\"}\n"+buildOutput+"{\"stream\":\"done\\n\"}\n")
	})
	client := Client{Socket: socket}
	t.Setenv("VMPAL_V1_API_URL", "https://ignored.invalid/v1/sandbox")
	var log strings.Builder
	res, err := client.BuildImage(t.Context(), dockerfile, &BuildOptions{Files: files, OnLog: func(chunk string) { log.WriteString(chunk) }})
	if err != nil {
		t.Fatal(err)
	}
	if res.ID == "" || res.StartedAt.IsZero() || res.Duration <= 0 || res.Status != "ready" || res.ImageID != testImageID || res.Truncated || res.Logs != log.String() || res.Logs != "step 1\ndone\n" {
		t.Error("incorrect build result")
	}
}

func TestCreateFromBuildKeepsEndpoint(t *testing.T) {
	for _, settings := range []bool{false, true} {
		t.Run(fmt.Sprintf("settings=%t", settings), func(t *testing.T) {
			for _, name := range []string{"VMPAL_V1_API_URL", "VMPAL_API_KEY", "VMPAL_SANDBOX_URL", "VMPAL_SANDBOX_KEY"} {
				t.Setenv(name, "")
			}
			api := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body struct {
					Image, Platform, Network string
					Key                      string `json:"idempotency_key"`
					Arch                     string `json:"cpu_arch"`
					Policy                   struct {
						Block bool `json:"block_all"`
					} `json:"network_policy"`
				}
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body.Image != testImageID {
					t.Error("create did not use immutable image")
				}
				if settings {
					if r.URL.Path != "/sandboxes" || r.Header.Get("Authorization") != "Bearer local-key" || body.Arch != "amd64" || !body.Policy.Block || body.Key != "build-42" {
						t.Error("wrong Settings create options or credentials")
					}
				} else if r.URL.Path != "/v1/sandboxes" || r.Header.Get("Authorization") != "Bearer native-key" || body.Platform != "linux/amd64" || body.Network != "off" || body.Key != "" {
					t.Error("wrong native create options or credentials")
				}
				if settings {
					fmt.Fprint(w, `{"id":"box","status":"running","user":"tester"}`)
				} else {
					fmt.Fprint(w, `{"id":"box","state":"ready","user":{"uid":1000,"gid":100}}`)
				}
			}))
			defer api.Close()
			socket := buildSocket(t, "vmpal", func(w http.ResponseWriter, r *http.Request) {
				switch r.URL.Path {
				case "/_vmpal/sandbox-api":
					if settings {
						t.Error("unexpected discovery")
					}
					fmt.Fprintf(w, "{\"api\":1,\"url\":%q,\"key\":\"native-key\"}", api.URL+"/v1")
				case "/build":
					q := r.URL.Query()
					if q.Get("networkmode") != "default" || q.Get("platform") != "linux/amd64" {
						t.Error("incorrect build options")
					}
					fmt.Fprint(w, "{\"stream\":\"one step\"}\n"+buildOutput)
				default:
					t.Error("unexpected route")
				}
			})
			t.Setenv("VMPAL_SANDBOX_SOCKET", socket)
			opts := &CreateOptions{Keep: true}
			build := &BuildOptions{Network: "internet", OnLog: func(string) {
				t.Setenv("VMPAL_V1_API_URL", api.URL+"/v1/sandbox")
				t.Setenv("VMPAL_API_KEY", "different")
				t.Setenv("VMPAL_SANDBOX_SOCKET", socket+".other")
			}}
			if settings {
				t.Setenv("VMPAL_V1_API_URL", api.URL)
				t.Setenv("VMPAL_API_KEY", "local-key")
				opts.Platform = "linux/amd64"
				opts.IdempotencyKey = "build-42"
			} else {
				build.Platform = "linux/amd64"
			}
			var client Client
			box, err := client.CreateFromBuild(t.Context(), "FROM scratch", build, opts)
			if err != nil {
				t.Fatal(err)
			}
			client.ClearBuilds()
			if box.BuildLogs() != "one step" || (&Sandbox{}).BuildLogs() != "" || len(client.ListBuilds("")) != 0 {
				t.Error("logs not scoped to originating handle")
			}
		})
	}
}

func TestBuildValidation(t *testing.T) {
	files := map[string][]byte{}
	for i := range 1025 {
		files[fmt.Sprint(i)] = nil
	}
	for _, s := range []string{"", " ", "\t\n", "\x00", "bad\xff", strings.Repeat("a", (1<<20)+1)} {
		if _, err := buildContext(s, nil); err == nil {
			t.Error("invalid Dockerfile")
		}
	}
	for _, path := range []string{"", "/root", "./x", "..", "a/../b", "a//b", "dir/", ".", "Dockerfile", "dOckerFile/a", "a\\b", "c:foo", "file\x00", "file\n", "file\u0085", "bad\xff", strings.Repeat("é", 51)} {
		if _, err := buildContext("FROM scratch", map[string][]byte{path: nil}); err == nil {
			t.Errorf("accepted %q", path)
		}
	}
	for _, invalid := range []map[string][]byte{files, {"a": nil, "a/b/c": nil}, {"large": make([]byte, 16<<20)}} {
		if _, err := buildContext("FROM scratch", invalid); err == nil {
			t.Error("invalid context")
		}
	}
	socket := buildSocket(t, "other", func(http.ResponseWriter, *http.Request) { t.Error("leaked context to unverified service") })
	t.Setenv("VMPAL_SANDBOX_SOCKET", socket)
	for _, address := range []string{"https://example.invalid", "http://127.0.0.1:123/v1/sandbox", "http://127.0.0.1:123/v1"} {
		c := Client{URL: address, Key: "private"}
		if result, err := c.BuildImage(t.Context(), "FROM scratch", nil); err == nil || result != nil {
			t.Error("accepted remote endpoint")
		}
	}
	client := &Client{Socket: socket}
	if _, err := client.CreateFromBuild(t.Context(), "FROM scratch", &BuildOptions{Platform: "linux/arm64"}, &CreateOptions{Platform: "linux/amd64"}); err == nil {
		t.Error("accepted conflicting platforms")
	}
	for _, opts := range []*BuildOptions{{Network: "host"}, {Timeout: -1}, {Platform: "windows/amd64"}} {
		if result, err := client.BuildImage(t.Context(), "FROM scratch", opts); err == nil || result != nil {
			t.Error("accepted invalid options")
		}
	}
	for _, opts := range []*CreateOptions{
		{Network: "host"}, {WakeOnRequest: true}, {CapacityRetry: -1},
		{CapacityRetry: time.Second}, {Secrets: []string{"TOKEN"}}, {IdempotencyKey: "build-42"},
	} {
		if _, err := client.CreateFromBuild(t.Context(), "FROM scratch", nil, opts); err == nil {
			t.Error("accepted invalid sandbox options")
		}
	}
	if len(client.ListBuilds("")) != 0 {
		t.Error("preflight errors recorded as builds")
	}
	if result, err := client.BuildImage(t.Context(), "FROM scratch", nil); err == nil || result.Status != "failed" {
		t.Error("accepted another Docker engine")
	}
}

func TestBuildStream(t *testing.T) {
	for _, output := range []string{"", "bad", buildOutput + "null", buildOutput + `{"aux":{}}`, buildOutput + `{"errorDetail":{}}`, buildOutput + `{"stream":null}`, "{\"aux\":{\"ID\":\"sha256:bad\"}}", buildOutput + "{\"error\":\"failure\"}", buildOutput + "{\"errorDetail\":{\"message\":\"trouble\"}}", buildOutput + strings.Replace(buildOutput, "abc", "fff", 1)} {
		var res BuildResult
		if id, err := (&Client{}).readBuild(strings.NewReader(output), nil, &res); err == nil || id != "" {
			t.Error("accepted bad stream")
		}
	}
	msg := strings.Repeat("語", 30000)
	line, _ := json.Marshal(map[string]string{"stream": msg})
	var res BuildResult
	var received string
	_, err := (&Client{}).readBuild(strings.NewReader(string(line)+"\n"+buildOutput), func(s string) { received += s }, &res)
	if err != nil || !res.Truncated || len(res.Logs) != 65535 || !utf8.ValidString(res.Logs) || !strings.HasSuffix(msg, res.Logs) || received != msg {
		t.Error("UTF-8 truncation or streaming failed")
	}
}

func TestBuildHistory(t *testing.T) {
	var fail atomic.Bool
	socket := buildSocket(t, "vmpal", func(w http.ResponseWriter, r *http.Request) {
		if fail.Load() {
			fmt.Fprint(w, "{\"errorDetail\":{\"message\":\"bad step\"},\"error\":\"other\"}\n")
			return
		}
		fmt.Fprint(w, buildOutput)
	})
	client := &Client{Socket: socket}
	var wg sync.WaitGroup
	for range 24 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			res, err := client.BuildImage(t.Context(), "FROM scratch", nil)
			if err != nil {
				t.Error(err)
				return
			}
			res.Status = "mutated"
			client.ListBuilds("")
		}()
	}
	wg.Wait()
	fail.Store(true)
	res, err := client.BuildImage(t.Context(), "FROM scratch", nil)
	if err == nil || res.ImageID != "" || res.Status != "failed" || res.Logs != "bad step" {
		t.Error("missing engine error")
	}
	all := client.ListBuilds("")
	if len(all) != 20 || all[0].ID != res.ID || len(client.ListBuilds(testImageID)) != 19 {
		t.Fatal("wrong history")
	}
	seen := map[string]bool{}
	for i, r := range all {
		if seen[r.ID] || i > 0 && r.Status != "ready" {
			t.Error("duplicate, aliased or invalid history entry")
		}
		seen[r.ID] = true
	}
	all[0].Status = "edited"
	if client.ListBuilds("")[0].Status != "failed" {
		t.Error("aliased history")
	}
}

func TestBuildTimeout(t *testing.T) {
	socket := buildSocket(t, "vmpal", func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		select {
		case <-r.Context().Done():
		case <-time.After(time.Second):
		}
	})
	client := &Client{Socket: socket}
	_, err := client.BuildImage(t.Context(), "FROM scratch", &BuildOptions{Timeout: 50 * time.Millisecond})
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Error("build timeout not enforced")
	}
}

func TestBuildLogRedaction(t *testing.T) {
	client := &Client{Key: "client-secret"}
	var result BuildResult
	var logged string
	data := `{"stream":"RUN private-instruction client-secret"}` + "\n" + buildOutput
	_, err := client.readBuild(strings.NewReader(data), func(s string) { logged += s }, &result)
	if err != nil || strings.Contains(logged+result.Logs, "client-secret") || !strings.Contains(result.Logs, "private-instruction") {
		t.Error("unexpected credential handling in build logs")
	}
	encoded, _ := json.Marshal(result)
	if strings.Contains(fmt.Sprintf("%v %#v %s", result, result, encoded), "private-instruction") {
		t.Error("printed build output automatically")
	}
}
