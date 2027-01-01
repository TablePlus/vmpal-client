package vmpal

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestDeferredCreationAndDiscovery(t *testing.T) {
	for _, prefix := range []string{"", "/v1/sandbox"} {
		t.Run("endpoint"+prefix, func(t *testing.T) {
			var polls atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if !strings.HasPrefix(r.URL.Path, prefix+"/") || r.Header.Get("Authorization") != "Bearer example" {
					t.Error("wrong endpoint or key")
				}
				q := r.URL.Query()
				switch r.Method + " " + strings.TrimPrefix(r.URL.Path, prefix) {
				case "POST /sandboxes":
					fmt.Fprint(w, `{"id":"a","status":"booting"}`)
				case "POST /sandboxes/from-vm":
					fmt.Fprint(w, `{"id":"vm_b","state":"creating","class":"vm"}`)
				case "GET /sandboxes/vm_b":
					polls.Add(1)
					fmt.Fprint(w, `{"id":"vm_b","state":"ready","class":"vm"}`)
				case "GET /sandboxes/a":
					if q.Get("wait") != "running" || q.Get("timeout_ms") == "" {
						t.Errorf("missing wait: %v", q)
					}
					switch polls.Add(1) {
					case 1:
						fmt.Fprint(w, `{"id":"a","status":"booting"}`)
					case 2:
						fmt.Fprint(w, `{"id":"a","status":"running"}`)
					case 4:
						fmt.Fprint(w, `{"id":"a","status":"failed","error":"boot failed"}`)
					default:
						fmt.Fprint(w, `{"id":"x","status":"running"}`)
					}
				case "GET /sandboxes/batch-wait":
					if q.Get("wait") != "running" || q.Get("timeout_ms") != "2000" || q.Get("ids") != "a,missing,vm_b" {
						t.Errorf("batch wait: %v", q)
					}
					fmt.Fprint(w, `{"sandboxes":[{"id":"vm_b","state":"ready","class":"vm"},{"id":"a","status":"booting"}]}`)
				case "GET /sandboxes/search":
					for k, v := range map[string]string{"q": "ci", "labels": `{"job":"a\u0026b"}`, "persistent": "false", "status": "running,queued,pending,assigned,booting", "class": "linux", "order": "asc", "sort": "name", "limit": "1", "cursor": "a"} {
						if q.Get(k) != v {
							t.Errorf("search filter %s: %v", k, q)
						}
					}
					fmt.Fprint(w, `{"sandboxes":[{"id":"a","status":"running"}],"total":3,"total_relation":"eq","next_cursor":"b"}`)
				default:
					t.Error("unexpected route", r.URL.Path)
					w.WriteHeader(404)
				}
			}))
			defer server.Close()
			c := &Client{URL: server.URL + prefix, Key: "example"}
			ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
			defer cancel()
			box, err := c.Create(ctx, "alpine", &CreateOptions{NoWait: true})
			if err != nil || polls.Load() != 0 {
				t.Fatal("did not return early", err)
			}
			if info, err := box.Wait(ctx, nil); err != nil || info.State != "ready" {
				t.Fatal("wait", info, err)
			}
			clone, err := c.CreateFromVM(ctx, "Dev", &CloneOptions{NoWait: true})
			if err != nil || polls.Load() != 2 {
				t.Fatal("did not defer clone", err)
			}
			if info, err := clone.Wait(ctx, nil); err != nil || info.ID != "vm_b" {
				t.Fatal("wait clone", info, err)
			}
			batch, err := c.BatchWait(ctx, []string{"a", "missing", clone.ID}, &WaitOptions{Timeout: 2 * time.Second})
			if err != nil || len(batch) != 2 || batch[0].State != "creating" || batch[1].ID != clone.ID {
				t.Fatal("batch", batch, err)
			}
			temporary := false
			page, err := c.Search(ctx, &SearchOptions{Q: "ci", Labels: map[string]string{"job": "a&b"}, Persistent: &temporary, Classes: []string{"linux"}, Status: []string{"ready", "creating"}, Sort: "name", Order: "asc", Limit: 1, Cursor: "a"})
			if err != nil || page.Total != 3 || page.NextCursor != "b" || len(page.Sandboxes) != 1 || page.Sandboxes[0].State != "ready" {
				t.Fatal("search", page, err)
			}
			for _, want := range []string{"boot failed", "different"} {
				if _, err := box.Wait(ctx, nil); err == nil || !strings.Contains(err.Error(), want) {
					t.Fatalf("wanted %q, got %v", want, err)
				}
			}
			cancel()
			if _, err := box.Wait(ctx, nil); !errors.Is(err, context.Canceled) {
				t.Error("canceled", err)
			}
		})
	}
}

func TestInvalidSandboxQueries(t *testing.T) {
	c := new(Client)
	for _, ids := range [][]string{nil, {"a", "a"}, {"../z"}, {"x,y"}, make([]string, 201)} {
		if _, err := c.BatchWait(t.Context(), ids, nil); err == nil || !strings.Contains(err.Error(), "ID") {
			t.Fatal("invalid IDs", err)
		}
	}
	if _, err := c.BatchWait(t.Context(), []string{"a"}, &WaitOptions{Timeout: 61 * time.Second}); err == nil || !strings.Contains(err.Error(), "timeout") {
		t.Error("timeout", err)
	}
	for _, opts := range []*SearchOptions{{Limit: 201}, {Classes: []string{"unknown"}}, {Status: []string{"unknown"}}} {
		if _, err := c.Search(t.Context(), opts); err == nil || strings.Contains(err.Error(), "key") {
			t.Error("bad filter", err)
		}
	}
}

func TestSearchAllAndFindByName(t *testing.T) {
	for _, prefix := range []string{"", "/v1/sandbox"} {
		t.Run("endpoint"+prefix, func(t *testing.T) {
			var calls atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				if r.Method != "GET" || r.URL.Path != prefix+"/sandboxes/search" || r.Header.Get("Authorization") != "Bearer original" {
					t.Error("wrong client")
				}
				q := r.URL.Query()
				switch q.Get("name") {
				case "CI & Test":
					if q.Get("cursor") == "" {
						fmt.Fprint(w, `{"sandboxes":[{"id":"a","status":"running","name":"CI & Test"},{"id":"gone","status":"deleting","name":"CI & Test"}],"next_cursor":"next"}`)
					} else {
						fmt.Fprint(w, `{"sandboxes":[{"id":"vm_b","class":"vm","state":"ready","name":"CI & Test"},{"id":"c","status":"stopped","name":"ci & test"}]}`)
					}
				case "missing":
					fmt.Fprint(w, `{"sandboxes":[]}`)
				case "loop":
					fmt.Fprint(w, `{"sandboxes":[],"next_cursor":"again"}`)
				default:
					if q.Get("labels") != `{"job":"build"}` || q.Get("limit") != "1" || q.Get("status") != "running" {
						t.Error("filters changed", q)
					}
					switch q.Get("cursor") {
					case "start":
						fmt.Fprint(w, `{"sandboxes":[{"id":"a","status":"running"}],"next_cursor":"C+/="}`)
					case "C+/=":
						fmt.Fprint(w, `{"sandboxes":[{"id":"b","status":"running"}]}`)
					default:
						t.Error("unexpected cursor", q)
					}
				}
			}))
			defer server.Close()
			c := &Client{URL: server.URL + prefix, Key: "original"}
			ctx := t.Context()
			options := &SearchOptions{Labels: map[string]string{"job": "build"}, Cursor: "start", Limit: 1, Status: []string{"ready"}}
			all := c.SearchAll(ctx, options)
			options.Labels["job"], options.Status[0], c.Key = "changed", "stopped", "other"
			if calls.Load() != 0 {
				t.Fatal("eagerly fetched a page")
			}
			for item, err := range all {
				if err != nil || item.ID != "a" {
					t.Fatal(item, err)
				}
				break
			}
			if calls.Load() != 1 {
				t.Fatal("prefetched next page")
			}
			var ids []string
			for item, err := range all {
				if err != nil {
					t.Fatal(err)
				}
				ids = append(ids, item.ID)
			}
			if fmt.Sprint(ids) != "[a b]" {
				t.Error(ids)
			}
			c.Key = "original"
			items, err := c.FindByName(ctx, "CI & Test")
			if err != nil || len(items) != 2 || items[0].ID != "a" || items[1].ID != "vm_b" {
				t.Fatal(items, err)
			}
			if found, err := c.FindByName(ctx, "missing"); err != nil || len(found) != 0 {
				t.Fatal(found, err)
			}
			if _, err := c.FindByName(ctx, "  "); err == nil {
				t.Error("accepted blank name")
			}
			if _, err := c.FindByName(ctx, "loop"); err == nil || !strings.Contains(err.Error(), "cursor") {
				t.Error("cursor", err)
			}
			stopped, cancel := context.WithCancel(ctx)
			cancel()
			for _, err := range c.SearchAll(stopped, nil) {
				if !errors.Is(err, context.Canceled) {
					t.Error(err)
				}
			}
			if calls.Load() != 8 {
				t.Errorf("unexpected %d requests", calls.Load())
			}
		})
	}
}

func TestDeferredNativeHoldBeforeWait(t *testing.T) {
	held := make(chan struct{}, 1)
	var polls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.Method + " " + r.URL.Path {
		case "POST /v1/sandboxes":
			fmt.Fprint(w, `{"id":"box","state":"creating"}`)
		case "GET /v1/sandboxes/box/hold":
			fmt.Fprintln(w)
			w.(http.Flusher).Flush()
			held <- struct{}{}
			<-r.Context().Done()
		case "GET /v1/sandboxes/box":
			polls.Add(1)
			if r.URL.Query().Get("wait") != "25" {
				t.Error("expected native wait in seconds")
			}
			fmt.Fprint(w, `{"id":"box","state":"ready"}`)
		case "DELETE /v1/sandboxes/box":
			w.WriteHeader(204)
		default:
			t.Error(r.URL.Path)
			w.WriteHeader(404)
		}
	}))
	defer server.Close()
	c := Client{URL: server.URL + "/v1", Key: "example"}
	ctx, cancel := context.WithTimeout(t.Context(), 4*time.Second)
	defer cancel()
	box, err := c.Create(ctx, "alpine", &CreateOptions{NoWait: true})
	if err != nil {
		t.Fatal(err)
	}
	defer box.release()
	select {
	case <-held:
	case <-ctx.Done():
		t.Fatal("native sandbox missing hold")
	}
	if polls.Load() != 0 {
		t.Fatal("polled before Wait")
	}
	if _, err := box.Wait(ctx, nil); err != nil || polls.Load() != 1 {
		t.Fatal("native wait", err)
	}
	if err := box.Delete(ctx); err != nil {
		t.Fatal(err)
	}
}
