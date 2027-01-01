package vmpal

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestComputerClone(t *testing.T) {
	const tree = `{
		"screen":{"width":1280,"height":800},
		"prompt":{"elements":[{"ref":"e1","role":"button","name":"Save"}]},
		"windows":[{"id":"a","app":"Editor","title":"Note","flags":["focused"],"box":[0,0,80,40],
			"elements":[{"ref":"e2","role":"textbox","name":"Save","x":12,"y":10},
				{"ref":"e3","role":"button","name":"Save as","states":["focused","enabled"]},
				{"ref":"e4","role":"button","text":"Save"}]},
			{"id":"b","elements":[{"ref":"e5","role":"Button","name":"SAVE"}]}],
		"shell":[{"ref":"e6","role":"button","name":"save"}]
	}`
	for name, prefix := range map[string]string{"native": "/v1", "local": "", "Fleet": "/v1/sandbox"} {
		t.Run(name, func(t *testing.T) {
			requests := make(chan map[string]any, 32)
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if !strings.HasPrefix(r.URL.Path, prefix+"/") || r.Header.Get("Authorization") != "Bearer test" {
					t.Error("wrong endpoint or credential")
					w.WriteHeader(401)
					return
				}
				switch r.Method + " " + strings.TrimPrefix(r.URL.Path, prefix) {
				case "POST /sandboxes/from-vm", "GET /sandboxes/vm_box":
					fmt.Fprint(w, `{"id":"vm_box","class":"vm","state":"ready"}`)
				case "POST /sandboxes/vm_box/computer":
					var body map[string]any
					if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
						t.Error(err)
						w.WriteHeader(400)
						return
					}
					requests <- body
					switch body["action"] {
					case "screenshot":
						if body["format"] == "jpeg" {
							fmt.Fprint(w, "\xff\xd8\xffpixels")
						} else {
							fmt.Fprint(w, "\x89PNG\r\n\x1a\npixels")
						}
					case "tree":
						fmt.Fprint(w, tree)
					case "position":
						fmt.Fprint(w, `{"x":0,"y":37}`)
					case "waitForElement":
						fmt.Fprint(w, `{"ok":true,"element":{"ref":"e3","role":"button","name":"Save as","x":24,"states":["enabled"]}}`)
					default:
						fmt.Fprint(w, `{"ok":true}`)
					}
				default:
					t.Error("unexpected route", r.URL.Path)
					w.WriteHeader(400)
				}
			}))
			defer server.Close()
			client := &Client{URL: server.URL + prefix, Key: "test"}
			ctx := t.Context()
			box, err := client.CreateFromVM(ctx, "Dev", nil)
			if err != nil {
				t.Fatal(err)
			}
			c := box.Computer
			if !fleetUUID.MatchString(c.session) || c.session[14] != '4' {
				t.Fatal("missing UUIDv4 desktop session")
			}
			check := func(err error, want string) {
				t.Helper()
				if err != nil {
					t.Fatal(err)
				}
				var body map[string]any
				if err := json.Unmarshal([]byte(want), &body); err != nil {
					t.Fatal(err)
				}
				select {
				case got := <-requests:
					if got["session"] != c.session {
						t.Error("wrong desktop session")
					}
					delete(got, "session")
					if !reflect.DeepEqual(body, got) {
						t.Errorf("sent %v, want %s", got, want)
					}
				default:
					t.Fatalf("missing request %s", want)
				}
			}
			png, err := c.Screenshot(ctx)
			check(err, `{"action":"screenshot"}`)
			if string(png) != "\x89PNG\r\n\x1a\npixels" {
				t.Fatal("missing default PNG")
			}
			jpeg, err := c.Screenshot(ctx, ScreenshotOptions{
				Region: []int{0, 10, 800, 600}, MaxWidth: 400, Format: "jpeg", Quality: 80, Cursor: true,
			})
			check(err, `{"action":"screenshot","region":[0,10,800,600],"maxWidth":400,"format":"jpeg","quality":80,"cursor":true}`)
			if string(jpeg) != "\xff\xd8\xffpixels" {
				t.Fatal("missing JPEG")
			}
			check(c.Click(ctx, 0, 1), `{"action":"click","x":0,"y":1}`)
			check(c.RightClick(ctx, 1, 2, "ctrl"), `{"action":"click","x":1,"y":2,"button":"right","modifiers":["ctrl"]}`)
			check(c.MiddleClick(ctx, 2, 3), `{"action":"click","x":2,"y":3,"button":"middle"}`)
			check(c.DoubleClick(ctx, 3, 4, "cmd"), `{"action":"click","x":3,"y":4,"count":2,"modifiers":["cmd"]}`)
			check(c.Click(ctx, 65535, 0, ClickOptions{Button: "left", Count: 3, Modifiers: []string{"shift", "alt"}}),
				`{"action":"click","x":65535,"y":0,"button":"left","count":3,"modifiers":["shift","alt"]}`)
			pos, err := c.Position(ctx)
			check(err, `{"action":"position"}`)
			if pos.X != 0 || pos.Y != 37 {
				t.Error(pos)
			}
			display, err := c.Display(ctx)
			check(err, `{"action":"tree"}`)
			if display.Width != 1280 || display.Height != 800 {
				t.Error(display)
			}
			windows, err := c.Windows(ctx)
			check(err, `{"action":"tree"}`)
			if len(windows) != 2 || windows[0].App != "Editor" || windows[0].Elements[0].X != 12 || windows[1].ID != "b" {
				t.Error(windows)
			}
			found, err := c.Find(ctx, &FindOptions{Name: "Save", Role: "BUTTON"})
			check(err, `{"action":"tree"}`)
			if len(found) != 3 || found[0].Ref != "e1" || found[1].Ref != "e5" || found[2].Ref != "e6" {
				t.Fatal("expected exact name and role matches in prompt, window, shell", found)
			}
			all, err := c.Find(ctx, nil)
			check(err, `{"action":"tree"}`)
			if len(all) != 6 {
				t.Fatal("missing elements", all)
			}
			filtered, err := c.Find(ctx, &FindOptions{Contains: "AVE", State: "ENABLED", WindowID: "a"})
			check(err, `{"action":"tree"}`)
			if len(filtered) != 1 || filtered[0].Ref != "e3" {
				t.Fatal("missing partial name and state match", filtered)
			}
			filtered, err = c.Find(ctx, &FindOptions{WindowID: "b", Contains: "ave"})
			check(err, `{"action":"tree"}`)
			if len(filtered) != 1 || filtered[0].Ref != "e5" {
				t.Fatal("matched controls outside window b", filtered)
			}
			filtered, err = c.Find(ctx, &FindOptions{WindowID: "B"})
			check(err, `{"action":"tree"}`)
			if len(filtered) != 0 {
				t.Fatal("window ID should be case-sensitive", filtered)
			}
			ready, err := c.WaitForElement(ctx, "Save as", ElementOptions{Role: "button"})
			check(err, `{"action":"waitForElement","name":"Save as","role":"button","timeoutMs":10000}`)
			if ready.Ref != "e3" || ready.Name != "Save as" || ready.X != 24 || !slices.Contains(ready.States, "enabled") {
				t.Error("incomplete element", ready)
			}
			check(c.WaitForText(ctx, "Ready"), `{"action":"waitForText","text":"Ready","timeoutMs":10000}`)
			text := strings.Repeat("🚀", 200) // Count Unicode scalars, not UTF-8 bytes.
			check(c.WaitForText(ctx, text), `{"action":"waitForText","text":"`+text+`","timeoutMs":10000}`)
			check(c.WaitForText(ctx, "Working", TextWaitOptions{Gone: true, Timeout: 30 * time.Second}),
				`{"action":"waitForText","text":"Working","gone":true,"timeoutMs":30000}`)
			check(c.WaitForIdle(ctx), `{"action":"waitForIdle","timeoutMs":10000}`)
			check(c.WaitForIdle(ctx, time.Millisecond), `{"action":"waitForIdle","timeoutMs":1}`)
			check(c.SmartClick(ctx, "Save as"), `{"action":"smartClick","name":"Save as","timeoutMs":10000}`)
			check(c.SmartClick(ctx, "Save", ElementOptions{Role: "button", Timeout: 2500 * time.Millisecond}),
				`{"action":"smartClick","name":"Save","role":"button","timeoutMs":2500}`)
			check(c.Fill(ctx, "Search", ""), `{"action":"fill","name":"Search","value":"","timeoutMs":10000}`)
			value := strings.Repeat("😄", 79) + "à" // 159 UTF-16 units.
			check(c.Fill(ctx, "Search", value, ElementOptions{Role: "textbox", Timeout: time.Second}),
				`{"action":"fill","name":"Search","value":"`+value+`","role":"textbox","timeoutMs":1000}`)
			check(c.ClickElement(ctx, found[0].Ref), `{"action":"clickElement","ref":"e1"}`)
			check(c.ClickText(ctx, "Save as"), `{"action":"clickElement","name":"Save as"}`)
			check(c.Focus(ctx, "e2"), `{"action":"focus","ref":"e2"}`)
			check(c.SetValue(ctx, "e2", "café"), `{"action":"setValue","ref":"e2","value":"café"}`)
			check(c.SetValue(ctx, "e2", ""), `{"action":"setValue","ref":"e2","value":""}`)
			check(c.Drag(ctx, 0, 1, 2, 3), `{"action":"drag","fromX":0,"fromY":1,"toX":2,"toY":3,"durationMs":500}`)
			check(c.Drag(ctx, 1, 2, 3, 4, 50*time.Millisecond), `{"action":"drag","fromX":1,"fromY":2,"toX":3,"toY":4,"durationMs":50}`)
			check(c.HoldKey(ctx, "a", 30*time.Second), `{"action":"holdKey","key":"a","durationMs":30000}`)
			check(c.KeyDown(ctx, "Shift"), `{"action":"keyDown","key":"Shift"}`)
			check(c.MouseDown(ctx), `{"action":"mouseDown"}`)
			check(c.Move(ctx, 10, 20), `{"action":"move","x":10,"y":20}`)
			check(c.MouseUp(ctx), `{"action":"mouseUp"}`)
			check(c.KeyUp(ctx, "Shift"), `{"action":"keyUp","key":"Shift"}`)
			check(c.ReleaseInput(ctx), `{"action":"releaseInput"}`)

			other, err := client.Connect(ctx, box.ID)
			if err != nil {
				t.Fatal(err)
			}
			if other.Computer.session == c.session {
				t.Fatal("reconnecting shared a desktop session")
			}
			c = other.Computer
			_, err = c.Tree(ctx)
			check(err, `{"action":"tree"}`)
		})
	}
}

func TestComputerValidation(t *testing.T) {
	ctx := t.Context()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Error("invalid input reached the guest")
		w.WriteHeader(400)
	}))
	defer server.Close()
	c := (&Client{URL: server.URL, Key: "test"}).sandbox("vm_box", true).Computer
	for _, opts := range []FindOptions{{Role: " "}, {Contains: "\t"}, {State: " "}, {WindowID: " "}} {
		if _, err := c.Find(ctx, &opts); err == nil {
			t.Error("accepted blank filter", opts)
		}
	}
	if _, err := c.WaitForElement(ctx, "Submit", ElementOptions{Role: " "}); err == nil {
		t.Error("accepted blank role")
	}
	if err := c.Fill(ctx, "Search", strings.Repeat("😄", 80)); err == nil || !strings.Contains(err.Error(), "SetValue") {
		t.Error("expected SetValue guidance for long values", err)
	}
	for _, opts := range []ScreenshotOptions{
		{Region: []int{}}, {Region: []int{0, 0, 1}}, {Region: []int{-1, 0, 1, 1}}, {Region: []int{1, 0, 1, 1}},
		{Region: []int{0, 2, 1, 1}}, {Region: []int{0, 0, 1, 65536}}, {MaxWidth: -1}, {MaxWidth: 8193},
		{Format: "jpg"}, {Quality: 90}, {Format: "png", Quality: 80}, {Format: "jpeg", Quality: -1}, {Format: "jpeg", Quality: 101},
	} {
		if _, err := c.Screenshot(ctx, opts); err == nil {
			t.Error("accepted invalid screenshot", opts)
		}
	}
	if _, err := c.Screenshot(ctx, ScreenshotOptions{}, ScreenshotOptions{}); err == nil {
		t.Error("accepted multiple screenshot options")
	}
	for i, err := range []error{
		c.Click(ctx, -1, 0), c.Click(ctx, 0, 65536), c.Click(ctx, 0, 0, ClickOptions{}, ClickOptions{}),
		c.Click(ctx, 0, 0, ClickOptions{Button: "other"}), c.Click(ctx, 0, 0, ClickOptions{Count: -1}),
		c.Click(ctx, 0, 0, ClickOptions{Count: 4}), c.Click(ctx, 0, 0, ClickOptions{Button: "right", Count: 2}),
		c.Click(ctx, 0, 0, ClickOptions{Button: "middle", Count: 3}), c.DoubleClick(ctx, 0, 0, "super"),
		c.RightClick(ctx, 0, 0, "ctrl", "ctrl"),
		c.Drag(ctx, -1, 0, 0, 0), c.Drag(ctx, 0, 0, 0, 65536),
		c.Drag(ctx, 0, 0, 1, 1, 49*time.Millisecond), c.Drag(ctx, 0, 0, 1, 1, 6*time.Second),
		c.Drag(ctx, 0, 0, 1, 1, time.Second, time.Second),
		c.HoldKey(ctx, "x", 0), c.HoldKey(ctx, "x", 31*time.Second),
		c.HoldKey(ctx, "x", time.Millisecond+1), c.HoldKey(ctx, " ", time.Second),
		c.KeyDown(ctx, ""), c.KeyUp(ctx, " "), c.ClickText(ctx, " "), c.ClickElement(ctx, ""),
		c.Focus(ctx, ""), c.SetValue(ctx, " ", "hi"),
		c.SmartClick(ctx, "  "), c.SmartClick(ctx, "\xff"), c.SmartClick(ctx, strings.Repeat("a", 4097)),
		c.SmartClick(ctx, "OK", ElementOptions{Timeout: 31 * time.Second}),
		c.SmartClick(ctx, "OK", ElementOptions{Role: strings.Repeat("é", 2049)}),
		c.SmartClick(ctx, "OK", ElementOptions{}, ElementOptions{}),
		c.Fill(ctx, " ", "ok"), c.Fill(ctx, "Name", "a\nb"), c.Fill(ctx, "Name", "a\u2028b"),
		c.Fill(ctx, "Name", "a\u200bb"),
		c.Fill(ctx, "Name", "\xff"), c.Fill(ctx, "Name", "a\x00b"), c.Fill(ctx, "Name", strings.Repeat("a", 160)),
		c.Fill(ctx, "Name", "ok", ElementOptions{Timeout: time.Nanosecond}),
		c.WaitForText(ctx, " "), c.WaitForText(ctx, strings.Repeat("é", 201)),
		c.WaitForText(ctx, "Ready", TextWaitOptions{Timeout: -time.Second}),
		c.WaitForText(ctx, "Ready", TextWaitOptions{}, TextWaitOptions{}),
		c.WaitForIdle(ctx, 0), c.WaitForIdle(ctx, time.Second, time.Second),
		c.WaitForIdle(ctx, time.Second+1), c.WaitForIdle(ctx, 30*time.Second+time.Millisecond),
	} {
		if err == nil {
			t.Errorf("accepted invalid input %d", i)
		}
	}
	image := (&Client{}).sandbox("linux", false)
	if err := image.Computer.MouseDown(ctx); err == nil || !strings.Contains(err.Error(), "VM clone") {
		t.Error("Linux image accepted desktop input", err)
	}
}

func TestComputerFailures(t *testing.T) {
	var attempts atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
		}
		switch body["action"] {
		case "screenshot":
			fmt.Fprint(w, "\x89PNG\r\n\x1a\n")
		case "mouseDown", "smartClick", "fill", "click":
			attempts.Add(1)
			conn, _, err := w.(http.Hijacker).Hijack()
			if err != nil {
				t.Error(err)
				return
			}
			conn.Close()
		case "clickElement":
			w.WriteHeader(409)
			fmt.Fprint(w, `{"message":"ambiguous"}`)
		default:
			fmt.Fprint(w, `{"ok":false,"x":0}`)
		}
	}))
	defer server.Close()
	ctx := t.Context()
	c := (&Client{URL: server.URL, Key: "test"}).sandbox("vm_box", true).Computer
	if err := c.MouseDown(ctx); err == nil || attempts.Load() != 1 {
		t.Fatal("lost input reply must fail without replay", err)
	}
	if err := c.SmartClick(ctx, "Save"); err == nil || attempts.Load() != 2 {
		t.Fatal("lost smart click reply must fail without replay", err)
	}
	if err := c.Fill(ctx, "Name", "demo"); err == nil || attempts.Load() != 3 {
		t.Fatal("lost fill reply must fail without replay", err)
	}
	if err := c.DoubleClick(ctx, 1, 2, "shift"); err == nil || attempts.Load() != 4 {
		t.Fatal("lost double click reply must fail without replay", err)
	}
	if _, err := c.Screenshot(ctx, ScreenshotOptions{Format: "jpeg"}); err == nil || !strings.Contains(err.Error(), "JPEG") {
		t.Fatal("accepted PNG for JPEG", err)
	}
	if err := c.WaitForText(ctx, "Ready"); err == nil {
		t.Fatal("accepted failed text wait")
	}
	if err := c.WaitForIdle(ctx); err == nil {
		t.Fatal("accepted failed idle wait")
	}
	if err := c.ClickText(ctx, "Save"); !hasStatus(err, 409) {
		t.Fatal("lost guest error", err)
	}
	if err := c.ReleaseInput(ctx); err == nil {
		t.Fatal("accepted failed input")
	}
	if _, err := c.Position(ctx); err == nil {
		t.Fatal("accepted missing Y coordinate")
	}
	if _, err := c.Display(ctx); err == nil {
		t.Fatal("accepted missing screen size")
	}
	if _, err := c.Windows(ctx); err == nil {
		t.Fatal("accepted missing window list")
	}
	if _, err := c.Find(ctx, nil); err == nil {
		t.Fatal("searched an incomplete tree")
	}
}

func TestComputerScreenshotSizeLimit(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Length", fmt.Sprint((64<<20)+1))
		w.WriteHeader(http.StatusOK)
	}))
	defer server.Close()
	c := (&Client{URL: server.URL, Key: "test"}).sandbox("vm_box", true).Computer
	if _, err := c.Screenshot(t.Context()); err == nil || !strings.Contains(err.Error(), "64 MiB") {
		t.Fatal("oversized response length was not rejected", err)
	}
}

func TestComputerWaitForElementResponse(t *testing.T) {
	const route = "POST /sandboxes/vm_box/computer"
	c := lifecycleClient(t, "/v1/sandbox",
		lifecycleStep{route, `{"ok":true}`},
		lifecycleStep{route, `{"ok":true,"element":{"ref":" ","role":"button"}}`},
		lifecycleStep{route, `{"ok":true,"element":{"ref":"el_1","role":" "}}`},
		lifecycleStep{route, `{"ok":false,"element":{"ref":"el_1","role":"button"}}`},
		lifecycleStep{route, `409 {"message":"ambiguous"}`},
	).sandbox("vm_box", true).Computer
	for i := 0; i < 4; i++ {
		if e, err := c.WaitForElement(t.Context(), "Save"); err == nil || e != nil {
			t.Fatalf("accepted malformed element %d: %v", i, e)
		}
	}
	if _, err := c.WaitForElement(t.Context(), "Save"); !hasStatus(err, 409) {
		t.Fatal("lost guest refusal", err)
	}
}

func TestComputerCaptureFailure(t *testing.T) {
	const image = "\x89PNG\r\n\x1a\nprivate image"
	const desktop = `{"screen":{"width":512,"height":512},"windows":[{"title":"private tree"}]}`
	for _, tc := range []struct {
		name        string
		unavailable []string
	}{
		{"complete", []string{}},
		{"no screenshot", []string{"screenshot"}},
		{"no tree", []string{"tree"}},
		{"neither", []string{"screenshot", "tree"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var calls atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != "POST" || r.URL.Path != "/v1/sandbox/sandboxes/vm_box/computer" || r.Header.Get("Authorization") != "Bearer test" {
					t.Error("unexpected route")
					w.WriteHeader(400)
					return
				}
				var body map[string]string
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil || len(body) != 2 || !fleetUUID.MatchString(body["session"]) {
					t.Error("unexpected payload", err)
					w.WriteHeader(400)
					return
				}
				action := body["action"]
				n := calls.Add(1)
				if (n != 1 || action != "screenshot") && (n != 2 || action != "tree") {
					t.Errorf("unexpected diagnostic action %q at step %d", action, n)
					w.WriteHeader(400)
					return
				}
				if slices.Contains(tc.unavailable, action) {
					w.WriteHeader(409)
					fmt.Fprint(w, `{"message":"private error"}`)
				} else if action == "tree" {
					fmt.Fprint(w, desktop)
				} else {
					fmt.Fprint(w, image)
				}
			}))
			defer server.Close()
			c := (&Client{URL: server.URL + "/v1/sandbox", Key: "test"}).sandbox("vm_box", true).Computer
			code := 42
			result := &Result{Stdout: "private stdout", Stderr: "private stderr", ExitCode: &code}
			d := c.CaptureFailure(t.Context(), result)
			if calls.Load() != 2 || d.CapturedAt.IsZero() || d.CapturedAt.Location() != time.UTC || !slices.Equal(d.Unavailable, tc.unavailable) {
				t.Fatalf("unexpected diagnostics %v", d)
			}
			if d.Result != result || *d.Result.ExitCode != 42 || d.Result.Stderr != "private stderr" || d.Result.Stdout != "private stdout" {
				t.Fatal("missing original result")
			}
			if (d.Tree == nil) != slices.Contains(tc.unavailable, "tree") || (d.Screenshot == nil) != slices.Contains(tc.unavailable, "screenshot") {
				t.Fatal("unexpected missing artifacts", d)
			}
			if d.Screenshot != nil && string(d.Screenshot) != image || d.Tree != nil && d.Tree["windows"] == nil {
				t.Fatal("invalid artifacts")
			}
			encoded, err := json.Marshal(d)
			if err != nil {
				t.Fatal(err)
			}
			var summary map[string]any
			if err := json.Unmarshal(encoded, &summary); err != nil || len(summary) != 3 || summary["capturedAt"] == nil || summary["unavailable"] == nil {
				t.Error("unexpected JSON summary")
			}
			if steps, ok := summary["steps"].([]any); !ok || len(steps) != 0 {
				t.Error("diagnostic reads appeared in the action history")
			}
			if strings.Contains(fmt.Sprintf("%v %+v %#v %#v %s", d, *d, d, *d, encoded), "private") {
				t.Error("diagnostics exposed sensitive data")
			}
		})
	}
}

func TestComputerCaptureFailureCancelled(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Error("cancelled diagnostics reached the guest")
	}))
	defer server.Close()
	c := (&Client{URL: server.URL, Key: "test"}).sandbox("vm_box", true).Computer
	d := c.CaptureFailure(ctx, nil)
	if d.Result != nil || !slices.Equal(d.Unavailable, []string{"screenshot", "tree"}) {
		t.Fatal("unexpected diagnostics", d)
	}
}

func TestComputerFailureTimeline(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		var body map[string]any
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
			w.WriteHeader(400)
			return
		}
		switch body["action"] {
		case "screenshot":
			fmt.Fprint(w, "\x89PNG\r\n\x1a\nprivate pixels")
		case "tree":
			fmt.Fprint(w, `{"screen":{"width":640,"height":480},"windows":[{"title":"private window"}]}`)
		case "smartClick":
			conn, _, err := w.(http.Hijacker).Hijack()
			if err != nil {
				t.Error(err)
				return
			}
			conn.Close()
		case "fill":
			w.WriteHeader(409)
			fmt.Fprint(w, `{"message":"private failure"}`)
		case "type":
			time.Sleep(3 * time.Millisecond)
			fmt.Fprint(w, `{"ok":true}`)
		case "position", "waitForElement":
			fmt.Fprint(w, `{"ok":true}`) // Missing required fields.
		case "press":
			fmt.Fprint(w, `{"ok":false}`)
		default:
			fmt.Fprint(w, `{"ok":true}`)
		}
	}))
	defer server.Close()
	client := &Client{URL: server.URL + "/v1/sandbox", Key: "test"}
	c := client.sandbox("vm_box", true).Computer
	copyOfC := c
	ctx := t.Context()
	if err := c.Type(ctx, "private text"); err != nil {
		t.Fatal(err)
	}
	if err := copyOfC.SetValue(ctx, "private reference", "private value"); err != nil {
		t.Fatal(err)
	}
	if err := c.Click(ctx, 12345, 54321); err != nil {
		t.Fatal(err)
	}
	if _, err := c.Windows(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err := c.Screenshot(ctx); err != nil {
		t.Fatal(err)
	}
	if err := copyOfC.SmartClick(ctx, "private selector"); err == nil {
		t.Fatal("expected lost reply")
	}
	if err := c.Fill(ctx, "private field", "private value"); !hasStatus(err, 409) {
		t.Fatal(err)
	}
	if err := c.Press(ctx, "private key"); err == nil {
		t.Fatal("accepted negative acknowledgement")
	}
	if _, err := c.Position(ctx); err == nil {
		t.Fatal("accepted malformed position")
	}
	if _, err := c.WaitForElement(ctx, "private label"); err == nil {
		t.Fatal("accepted malformed element")
	}
	if err := c.WaitForIdle(ctx, 0); err == nil {
		t.Fatal("invalid call should fail locally")
	}
	want := []string{"type", "setValue", "click", "tree", "screenshot", "smartClick", "fill", "press", "position", "waitForElement"}
	d := c.CaptureFailure(ctx, nil)
	if len(d.Steps) != len(want) || int(calls.Load()) != len(want)+2 {
		t.Fatalf("steps %v, requests %d", d.Steps, calls.Load())
	}
	for i, step := range d.Steps {
		if step.Action != want[i] || step.OK != (i < 5) || step.ElapsedMS < 0 {
			t.Errorf("unexpected step %d: %+v", i, step)
		}
	}
	if d.Steps[0].ElapsedMS == 0 {
		t.Error("missing duration for delayed request")
	}
	encoded, err := json.Marshal(d)
	if err != nil {
		t.Fatal(err)
	}
	var summary struct{ Steps []map[string]any }
	if err := json.Unmarshal(encoded, &summary); err != nil || len(summary.Steps) != len(want) {
		t.Fatal("invalid history")
	}
	for i, step := range summary.Steps {
		if len(step) != 3 || step["action"] != want[i] || step["ok"] != d.Steps[i].OK || step["elapsedMs"] != float64(d.Steps[i].ElapsedMS) {
			t.Error("excess or missing step data")
		}
	}
	for _, private := range []string{"private", "vm_box", c.session} {
		if strings.Contains(fmt.Sprintf("%v %+v %#v %s", d, *d, d, encoded), private) {
			t.Error("diagnostics leaked private data")
		}
	}
	d.Steps[0].Action = "edited"
	if next := copyOfC.CaptureFailure(ctx, nil); len(next.Steps) != len(want) || next.Steps[0].Action != "type" {
		t.Error("snapshot mutated history", next.Steps)
	}
	other := client.sandbox("vm_box", true).Computer.CaptureFailure(ctx, nil)
	if len(other.Steps) != 0 {
		t.Error("other handle shared history")
	}
	for i := 0; i < 31; i++ {
		if err := copyOfC.Move(ctx, i, 0); err != nil {
			t.Fatal(err)
		}
	}
	bounded := c.CaptureFailure(ctx, nil)
	if len(bounded.Steps) != 32 || bounded.Steps[0].Action != "waitForElement" || bounded.Steps[0].OK {
		t.Fatal("incorrect history bound", bounded.Steps)
	}
	for _, step := range bounded.Steps[1:] {
		if !step.OK || step.Action != "move" {
			t.Fatal(step)
		}
	}
	if d.Steps[0].Action != "edited" {
		t.Error("later calls overwrote previous report")
	}
	if int(calls.Load()) != len(want)+31+4*2 {
		t.Error("unexpected replay or extra requests", calls.Load())
	}
}

func TestComputerConcurrentHistory(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprint(w, `{"ok":true}`)
	}))
	defer server.Close()
	c := (&Client{URL: server.URL, Key: "test"}).sandbox("vm_box", true).Computer
	done := make(chan error, 40)
	for i := 0; i < 40; i++ {
		go func(pc Computer) {
			err := pc.Move(t.Context(), i, i)
			_ = pc.history.snapshot()
			done <- err
		}(c)
	}
	for i := 0; i < 40; i++ {
		if err := <-done; err != nil {
			t.Error(err)
		}
	}
	if n := len(c.history.snapshot()); n != 32 {
		t.Errorf("got %d steps", n)
	}
}
