package vmpal

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"strings"
	"time"
)

// Computer controls a VM clone or a Linux desktop started with StartDesktop.
// On VM clones, element references and held inputs belong to this handle.
// Connecting again starts a new session. Release held input promptly.
// VMPal also releases it after 15 seconds idle.
type Computer struct {
	box     *Sandbox
	session string
	history *desktopHistory
}

// Recordings manages videos of this VM clone's desktop.
func (c Computer) Recordings() *Recordings { return &Recordings{computer: c} }

func (c Computer) available() error {
	if c.box == nil {
		return errors.New("use a VM clone or a Linux image with a Settings or Fleet key and StartDesktop")
	}
	return nil
}

// ScreenshotOptions crops in default screenshot pixels before scaling.
// Leave fields at their zero values to keep the host defaults.
type ScreenshotOptions struct {
	Region   []int  // Left, top, right, bottom. Each coordinate is 0 to 65535.
	MaxWidth int    // Downscale to at most this width, 1 to 8192 pixels.
	Format   string // "png" (default) or "jpeg".
	Quality  int    // JPEG only, 1 to 100.
	Cursor   bool   // Mark the last pointer position sent by VMPal.
}

// Screenshot returns the sandbox's desktop as PNG by default. Click coordinates
// still refer to a full-size screenshot when a crop or resize is requested.
func (c Computer) Screenshot(ctx context.Context, options ...ScreenshotOptions) (data []byte, err error) {
	if err := c.available(); err != nil {
		return nil, err
	}
	var o ScreenshotOptions
	if len(options) > 1 {
		return nil, errors.New("provide at most one set of screenshot options")
	}
	if len(options) == 1 {
		o = options[0]
	}
	request := map[string]any{"action": "screenshot", "session": c.session}
	if r := o.Region; r != nil {
		if len(r) != 4 || r[0] < 0 || r[1] < 0 || r[2] > 65535 || r[3] > 65535 || r[0] >= r[2] || r[1] >= r[3] {
			return nil, errors.New("region must be [left, top, right, bottom] with positive area and coordinates from 0 to 65535")
		}
		request["region"] = r
	}
	if o.MaxWidth != 0 {
		if o.MaxWidth < 1 || o.MaxWidth > 8192 {
			return nil, errors.New("maxWidth must be from 1 to 8192")
		}
		request["maxWidth"] = o.MaxWidth
	}
	if o.Format != "" {
		if o.Format != "png" && o.Format != "jpeg" {
			return nil, errors.New("screenshot format must be png or jpeg")
		}
		request["format"] = o.Format
	}
	if o.Quality != 0 {
		if o.Format != "jpeg" || o.Quality < 1 || o.Quality > 100 {
			return nil, errors.New("quality requires jpeg format and a value from 1 to 100")
		}
		request["quality"] = o.Quality
	}
	if o.Cursor {
		request["cursor"] = true
	}
	path, err := sandboxPath(c.box.ID)
	if err != nil {
		return nil, err
	}
	ctx, cancel := context.WithTimeout(ctx, 85*time.Second)
	defer cancel()
	body, err := json.Marshal(request)
	if err != nil {
		return nil, err
	}
	defer c.history.record("screenshot", time.Now(), &err)
	res, err := c.box.client.openResponse(ctx, "POST", path+"/computer", nil, body, nil)
	if err != nil {
		return nil, err
	}
	defer res.Body.Close()
	const limit = 64 << 20
	if res.ContentLength > limit {
		return nil, errors.New("screenshot exceeds 64 MiB")
	}
	data, err = io.ReadAll(io.LimitReader(res.Body, limit+1))
	if err != nil {
		return nil, err
	}
	if len(data) > limit {
		return nil, errors.New("screenshot exceeds 64 MiB")
	}
	if o.Format == "jpeg" {
		if !bytes.HasPrefix(data, []byte("\xff\xd8\xff")) {
			return nil, errors.New("invalid JPEG screenshot from VMPal")
		}
	} else if !bytes.HasPrefix(data, []byte("\x89PNG\r\n\x1a\n")) {
		return nil, errors.New("invalid PNG screenshot from VMPal")
	}
	return data, nil
}

func (c Computer) call(ctx context.Context, request map[string]any, out any) error {
	if err := c.available(); err != nil {
		return err
	}
	request["session"] = c.session
	// Input has side effects. Never replay a click or keystroke after a lost reply.
	return c.box.call(ctx, "POST", "/computer", nil, request, out, false)
}

// Tree returns the screen and accessible windows and elements supplied by the guest.
func (c Computer) Tree(ctx context.Context) (tree map[string]any, err error) {
	defer c.history.record("tree", time.Now(), &err)
	err = c.call(ctx, map[string]any{"action": "tree"}, &tree)
	if err == nil && tree == nil {
		return nil, errors.New("missing accessibility tree from VMPal")
	}
	return tree, err
}

func (c Computer) input(ctx context.Context, request map[string]any) (err error) {
	defer c.history.record(request["action"].(string), time.Now(), &err)
	var result struct {
		OK bool `json:"ok"`
	}
	if err := c.call(ctx, request, &result); err != nil {
		return err
	}
	if !result.OK {
		return errors.New("VMPal could not apply the input")
	}
	return nil
}

// ClickOptions describes one host gesture. Zero values give one left click.
type ClickOptions struct {
	Button    string   // "left", "right" or "middle".
	Count     int      // 1 to 3. Only left clicks can repeat.
	Modifiers []string // Any combination of "shift", "ctrl", "alt" and "cmd".
}

// Click clicks at the given full-size screenshot pixel. The host sends the
// modifiers and all clicks together. A lost response is never retried.
func (c Computer) Click(ctx context.Context, x, y int, options ...ClickOptions) error {
	if min(x, y) < 0 || max(x, y) > 65535 {
		return errors.New("click coordinates must be from 0 to 65535")
	}
	var o ClickOptions
	if len(options) > 1 {
		return errors.New("provide at most one set of click options")
	}
	if len(options) == 1 {
		o = options[0]
	}
	request := map[string]any{"action": "click", "x": x, "y": y}
	if o.Button != "" {
		if o.Button != "left" && o.Button != "right" && o.Button != "middle" {
			return errors.New("button must be left, right or middle")
		}
		request["button"] = o.Button
	}
	if o.Count != 0 {
		if o.Count < 1 || o.Count > 3 || (o.Count > 1 && o.Button != "" && o.Button != "left") {
			return errors.New("count must be 1 to 3 and only left clicks can repeat")
		}
		request["count"] = o.Count
	}
	if len(o.Modifiers) > 0 {
		seen := make(map[string]bool)
		for _, key := range o.Modifiers {
			if seen[key] || (key != "shift" && key != "ctrl" && key != "alt" && key != "cmd") {
				return errors.New("use each modifier at most once from shift, ctrl, alt and cmd")
			}
			seen[key] = true
		}
		request["modifiers"] = o.Modifiers
	}
	return c.input(ctx, request)
}

// RightClick clicks the right button with optional modifiers.
func (c Computer) RightClick(ctx context.Context, x, y int, modifiers ...string) error {
	return c.Click(ctx, x, y, ClickOptions{Button: "right", Modifiers: modifiers})
}

// MiddleClick clicks the middle button with optional modifiers.
func (c Computer) MiddleClick(ctx context.Context, x, y int, modifiers ...string) error {
	return c.Click(ctx, x, y, ClickOptions{Button: "middle", Modifiers: modifiers})
}

// DoubleClick double-clicks the left button with optional modifiers.
func (c Computer) DoubleClick(ctx context.Context, x, y int, modifiers ...string) error {
	return c.Click(ctx, x, y, ClickOptions{Count: 2, Modifiers: modifiers})
}

// Move moves the pointer to the given screenshot pixel.
func (c Computer) Move(ctx context.Context, x, y int) error {
	return c.input(ctx, map[string]any{"action": "move", "x": x, "y": y})
}

// Scroll scrolls at the given pixel. Positive deltas go right and down.
func (c Computer) Scroll(ctx context.Context, x, y, deltaX, deltaY int) error {
	return c.input(ctx, map[string]any{"action": "scroll", "x": x, "y": y, "deltaX": deltaX, "deltaY": deltaY})
}

// Type types text using the guest keyboard.
func (c Computer) Type(ctx context.Context, text string) error {
	return c.input(ctx, map[string]any{"action": "type", "text": text})
}

// Press sends one key or chord, for example "Enter" or "ctrl+s".
func (c Computer) Press(ctx context.Context, key string) error {
	return c.input(ctx, map[string]any{"action": "press", "key": key})
}

// Drag moves the pointer between two screenshot pixels with the left button
// held. The optional duration is 50 to 5000 whole milliseconds, default 500.
func (c Computer) Drag(ctx context.Context, fromX, fromY, toX, toY int, duration ...time.Duration) error {
	if min(fromX, fromY, toX, toY) < 0 || max(fromX, fromY, toX, toY) > 65535 {
		return errors.New("drag coordinates must be from 0 to 65535")
	}
	d := 500 * time.Millisecond
	if len(duration) == 1 {
		d = duration[0]
	}
	if len(duration) > 1 || d < 50*time.Millisecond || d > 5*time.Second || d%time.Millisecond != 0 {
		return errors.New("provide one drag duration of 50 to 5000 whole milliseconds")
	}
	return c.input(ctx, map[string]any{
		"action": "drag", "fromX": fromX, "fromY": fromY, "toX": toX, "toY": toY, "durationMs": d.Milliseconds(),
	})
}

// CursorPosition locates the pointer in screenshot pixels.
type CursorPosition struct {
	X int `json:"x"`
	Y int `json:"y"`
}

// Position returns the last pointer coordinates VMPal sent, in screenshot pixels.
func (c Computer) Position(ctx context.Context) (position *CursorPosition, err error) {
	defer c.history.record("position", time.Now(), &err)
	var p struct{ X, Y *int }
	if err := c.call(ctx, map[string]any{"action": "position"}, &p); err != nil {
		return nil, err
	}
	if p.X == nil || p.Y == nil || *p.X < 0 || *p.Y < 0 {
		return nil, errors.New("invalid pointer position from VMPal")
	}
	return &CursorPosition{X: *p.X, Y: *p.Y}, nil
}

// MouseDown holds the left button at the current pointer position.
// Use MouseUp or ReleaseInput on this handle to release it.
func (c Computer) MouseDown(ctx context.Context) error {
	return c.input(ctx, map[string]any{"action": "mouseDown"})
}

// MouseUp releases the left button held by MouseDown.
func (c Computer) MouseUp(ctx context.Context) error {
	return c.input(ctx, map[string]any{"action": "mouseUp"})
}

// HoldKey holds a key in the guest for 1 to 30000 milliseconds, then releases it.
func (c Computer) HoldKey(ctx context.Context, key string, duration time.Duration) error {
	if strings.TrimSpace(key) == "" {
		return errors.New("specify a key to hold")
	}
	if duration < time.Millisecond || duration > 30*time.Second || duration%time.Millisecond != 0 {
		return errors.New("provide a hold duration of 1 to 30000 whole milliseconds")
	}
	return c.input(ctx, map[string]any{"action": "holdKey", "key": key, "durationMs": duration.Milliseconds()})
}

// KeyDown holds a key. Use KeyUp or ReleaseInput on this handle to release it.
func (c Computer) KeyDown(ctx context.Context, key string) error {
	if strings.TrimSpace(key) == "" {
		return errors.New("specify a key to press")
	}
	return c.input(ctx, map[string]any{"action": "keyDown", "key": key})
}

// KeyUp releases a key held by KeyDown.
func (c Computer) KeyUp(ctx context.Context, key string) error {
	if strings.TrimSpace(key) == "" {
		return errors.New("specify a key to release")
	}
	return c.input(ctx, map[string]any{"action": "keyUp", "key": key})
}

// ReleaseInput releases any keys and buttons held by this handle.
func (c Computer) ReleaseInput(ctx context.Context) error {
	return c.input(ctx, map[string]any{"action": "releaseInput"})
}
