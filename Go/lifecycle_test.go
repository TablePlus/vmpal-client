package vmpal

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
)

type lifecycleStep struct {
	route, reply string
}

func lifecycleClient(t *testing.T, prefix string, steps ...lifecycleStep) *Client {
	t.Helper()
	var calls atomic.Int32
	h := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		route := r.Method + " " + strings.TrimPrefix(r.URL.Path, prefix)
		i := int(calls.Add(1)) - 1
		if i >= len(steps) || steps[i].route != route || !strings.HasPrefix(r.URL.Path, prefix+"/") || r.Header.Get("Authorization") != "Bearer original" {
			t.Errorf("unexpected request #%d: %s %s", i, r.Method, r.URL)
			w.WriteHeader(400)
			return
		}
		var body map[string]any
		if r.ContentLength > 0 {
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				t.Error(err)
			}
		}
		switch route {
		case "POST /sandboxes":
			if body["persistent"] != true || body["lifecycle_policy"].(map[string]any)["wake_on_request"] != true {
				t.Errorf("missing lifecycle settings %v", body)
			}
			if body["volumes"] != nil {
				mounts := body["volumes"].([]any)
				if len(mounts) != 1 || mounts[0].(map[string]any)["mount_path"] != "/mnt/data" {
					t.Errorf("unexpected volume %v", body)
				}
			}
		case "POST /sandboxes/a/fork":
			if body["memory"] != false {
				t.Errorf("expected disk-only fork, got %v", body)
			}
		case "POST /volumes":
			if body["size_gib"] != float64(4) {
				t.Errorf("volume size %v", body)
			}
		case "PATCH /sandboxes/a/lifecycle-policy":
			if len(body) != 1 || body["wake_on_request"] != false {
				t.Errorf("patch should preserve omitted options: %v", body)
			}
		}
		if strings.HasPrefix(steps[i].reply, "409 ") {
			w.WriteHeader(409)
		}
		fmt.Fprint(w, strings.TrimPrefix(steps[i].reply, "409 "))
	}))
	t.Cleanup(func() {
		h.Close()
		if int(calls.Load()) != len(steps) {
			t.Errorf("got %d requests, expected %d", calls.Load(), len(steps))
		}
	})
	return &Client{URL: h.URL + prefix, Key: "original"}
}

func TestPersistentLifecycle(t *testing.T) {
	ctx := t.Context()
	for _, prefix := range []string{"", "/v1/sandbox"} {
		c := lifecycleClient(t, prefix,
			lifecycleStep{"POST /sandboxes", `{"id":"a","status":"running"}`},
			lifecycleStep{"GET /sandboxes", `{"sandboxes":[{"id":"a","status":"stopped","name":"Saved build","persistent":true},{"id":"b","status":"paused","persistent":true}]}`},
			lifecycleStep{"GET /sandboxes/a", `{"id":"a","status":"stopped","persistent":true}`},
			lifecycleStep{"POST /sandboxes/a/start", `{"id":"a","status":"booting"}`},
			lifecycleStep{"GET /sandboxes/a", `{"id":"a","status":"running"}`},
			lifecycleStep{"POST /sandboxes/a/pause", `{"id":"a","status":"pausing"}`},
			lifecycleStep{"GET /sandboxes/a", `{"id":"a","status":"pausing"}`},
			lifecycleStep{"GET /sandboxes/a", `{"id":"a","status":"paused"}`},
			lifecycleStep{"POST /sandboxes/a/resume", `{"id":"a","status":"booting"}`},
			lifecycleStep{"GET /sandboxes/a", `{"id":"a","status":"running"}`},
			lifecycleStep{"POST /sandboxes/a/restart", `{"id":"a","status":"stopping"}`},
			lifecycleStep{"GET /sandboxes/a", `{"id":"a","status":"running","error":"disk failed"}`},
			lifecycleStep{"POST /sandboxes/a/stop", `{"id":"a","status":"stopping"}`},
			lifecycleStep{"GET /sandboxes/a", `{"id":"a","status":"stopped"}`},
			lifecycleStep{"PATCH /sandboxes/a/lifecycle-policy", `{}`},
			lifecycleStep{"PUT /sandboxes/a/labels", `{}`},
			lifecycleStep{"POST /sandboxes/a/reset-idle-timer", `{}`},
		)
		_, err := c.Create(ctx, "alpine", &CreateOptions{Persistent: true, WakeOnRequest: true})
		if err != nil {
			t.Fatal(err)
		}
		all, err := c.List(ctx)
		if err != nil || len(all) != 2 || all[0].State != "stopped" || !all[0].Persistent || all[1].State != "paused" {
			t.Fatalf("list: %v, %v", all, err)
		}
		box, err := c.Connect(ctx, "a")
		if err != nil {
			t.Fatal(err)
		}
		t.Setenv("VMPAL_API_KEY", "different")
		for _, action := range []func(context.Context) error{box.Boot, box.Pause, box.Resume} {
			if err := action(ctx); err != nil {
				t.Fatal(err)
			}
		}
		if err := box.Restart(ctx); err == nil || !strings.Contains(err.Error(), "disk failed") {
			t.Fatal("restart should fail", err)
		}
		if err := box.Stop(ctx); err != nil {
			t.Fatal(err)
		}
		wake := false
		if err := box.SetLifecycle(ctx, LifecyclePolicy{WakeOnRequest: &wake}); err != nil {
			t.Fatal(err)
		}
		if err := box.SetLabels(ctx, map[string]string{}); err != nil {
			t.Fatal(err)
		}
		if err := box.ResetIdleTimer(ctx); err != nil {
			t.Fatal(err)
		}
	}
}

func TestForkOnlyCleansFailedChild(t *testing.T) {
	ctx := t.Context()
	c := lifecycleClient(t, "/v1/sandbox",
		lifecycleStep{"GET /sandboxes/a", `{"id":"a","status":"running"}`},
		lifecycleStep{"POST /sandboxes/a/fork", `{"id":"a","forked_from":"a","status":"booting"}`},
		lifecycleStep{"POST /sandboxes/a/fork", `{"id":"b","forked_from":"a","status":"booting"}`},
		lifecycleStep{"GET /sandboxes/b", `{"id":"b","status":"stopped","error":"could not start"}`},
		lifecycleStep{"DELETE /sandboxes/b", `{}`},
		lifecycleStep{"POST /sandboxes/a/fork", `{"id":"c","forked_from":"a","status":"stopped"}`},
		lifecycleStep{"POST /sandboxes/a/fork", `{"id":"d","forked_from":"a","status":"booting"}`},
		lifecycleStep{"GET /sandboxes/d", `{"id":"d","status":"running"}`},
	)
	box, err := c.Connect(ctx, "a")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := box.Fork(ctx); err == nil {
		t.Fatal("accepted own ID")
	}
	if _, err := box.Fork(ctx, "bad"); err == nil || !strings.Contains(err.Error(), "could not start") {
		t.Fatal(err)
	}
	for _, id := range []string{"c", "d"} {
		child, err := box.Fork(ctx)
		if err != nil || child.ID != id || child.client != box.client {
			t.Fatalf("child: %v %v", child, err)
		}
	}
}

func TestForkCancelAfterAcceptance(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	var removed atomic.Int32
	h := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.Method + " " + r.URL.Path {
		case "POST /sandboxes/a/fork":
			fmt.Fprint(w, `{"id":"b","forked_from":"a","status":"booting"}`)
		case "GET /sandboxes/b":
			cancel()
			<-r.Context().Done()
		case "DELETE /sandboxes/b":
			removed.Add(1)
			w.WriteHeader(202)
		default:
			t.Errorf("unexpected %s", r.URL)
			w.WriteHeader(400)
		}
	}))
	defer h.Close()
	s := (&Client{URL: h.URL, Key: "only", keyed: true}).sandbox("a", false)
	if _, err := s.Fork(ctx); !errors.Is(err, context.Canceled) || removed.Load() != 1 {
		t.Fatalf("cleanup: %d, %v", removed.Load(), err)
	}
}

func TestLocalDisks(t *testing.T) {
	ctx := t.Context()
	c := lifecycleClient(t, "",
		lifecycleStep{"POST /volumes", `{"id":"vol_data","size_gib":4}`},
		lifecycleStep{"GET /volumes", `{"volumes":[{"id":"vol_data"}],"next_cursor":"z"}`},
		lifecycleStep{"GET /volumes", `{"volumes":[{"id":"vol_old"}],"next_cursor":null}`},
		lifecycleStep{"GET /volumes/data", `{"id":"vol_data","size_gib":4}`},
		lifecycleStep{"POST /sandboxes", `{"id":"a","status":"running"}`},
		lifecycleStep{"DELETE /volumes/vol_data", `409 {"message":"busy"}`},
		lifecycleStep{"DELETE /sandboxes/a", `{}`},
		lifecycleStep{"DELETE /volumes/vol_data", ""},
		lifecycleStep{"GET /sandboxes/b", `{"id":"b","status":"stopped"}`},
		lifecycleStep{"POST /sandboxes/b/images", `{"id":"disk","status":"ready"}`},
		lifecycleStep{"GET /images/disk", `{"id":"disk","disk_mib":8192}`},
		lifecycleStep{"GET /images", `{"images":[{"id":"disk"}]}`},
		lifecycleStep{"GET /images/build", `{"id":"disk","name":"build"}`},
		lifecycleStep{"DELETE /images/disk", ""},
	)
	v, err := c.CreateVolume(ctx, "data", 4)
	if err != nil || v.SizeGiB != 4 {
		t.Fatal(v, err)
	}
	if all, err := c.ListVolumes(ctx); err != nil || len(all) != 2 {
		t.Fatal(all, err)
	}
	if vol, err := c.GetVolume(ctx, "data"); err != nil || vol.ID != v.ID {
		t.Fatal(vol, err)
	}
	box, err := c.Create(ctx, "alpine", &CreateOptions{Persistent: true, WakeOnRequest: true, Volumes: []VolumeMount{{Volume: v.ID, MountPath: "/mnt/data"}}})
	if err != nil {
		t.Fatal(err)
	}
	if err := c.DeleteVolume(ctx, v.ID); !hasStatus(err, 409) {
		t.Fatal(err)
	}
	if err := box.Delete(ctx); err != nil {
		t.Fatal(err)
	}
	if err := c.DeleteVolume(ctx, v.ID); err != nil {
		t.Fatal(err)
	}
	box, err = c.Connect(ctx, "b")
	if err != nil {
		t.Fatal(err)
	}
	img, err := box.CaptureImage(ctx, "build")
	if err != nil || img.DiskMiB != 8192 {
		t.Fatal(img, err)
	}
	if all, err := c.ListImages(ctx); err != nil || len(all) != 1 {
		t.Fatal(all, err)
	}
	if got, err := c.GetImage(ctx, "build"); err != nil || got.ID != img.ID {
		t.Fatal(got, err)
	}
	if err := c.DeleteImage(ctx, img.ID); err != nil {
		t.Fatal(err)
	}
}

func TestLifecycleInvalidOptions(t *testing.T) {
	c := lifecycleClient(t, "")
	ctx := t.Context()
	for _, opts := range []CreateOptions{{WakeOnRequest: true}, {OnIdleTimeout: "pause"}, {Volumes: []VolumeMount{{Volume: "vol_data", MountPath: "/mnt/scratch"}}}} {
		if _, err := c.Create(ctx, "alpine", &opts); err == nil {
			t.Fatal("accepted invalid option", opts)
		}
	}
	for _, name := range []string{"..", "search", "disk/other", "%2e"} {
		if err := c.DeleteImage(ctx, name); err == nil {
			t.Fatal(name)
		}
	}
	if err := c.sandbox("vm_clone", true).Stop(ctx); err == nil {
		t.Fatal("accepted clone")
	}
	native := &Client{URL: c.URL + "/v1", Key: "original"}
	if _, err := native.Create(ctx, "alpine", &CreateOptions{Persistent: true}); err == nil {
		t.Fatal("accepted native")
	}
	if _, err := native.ListVolumes(ctx); err == nil {
		t.Fatal("accepted native storage")
	}
}
