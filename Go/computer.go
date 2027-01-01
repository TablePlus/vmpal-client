package vmpal

import (
	"bytes"
	"context"
	"errors"
	"io"
	"time"
)

// Computer controls the desktop inside a VM clone.
type Computer struct{ box *Sandbox }

func (c Computer) available() error {
	if c.box == nil {
		return errors.New("computer use requires a VM clone. Use CreateFromVM or connect to its sandbox ID")
	}
	return nil
}

// Screenshot returns a PNG of the clone's desktop.
func (c Computer) Screenshot(ctx context.Context) ([]byte, error) {
	if err := c.available(); err != nil {
		return nil, err
	}
	path, err := sandboxPath(c.box.ID)
	if err != nil {
		return nil, err
	}
	ctx, cancel := context.WithTimeout(ctx, 85*time.Second)
	defer cancel()
	r, err := c.box.client.open(ctx, "POST", path+"/computer", nil, []byte(`{"action":"screenshot"}`), nil)
	if err != nil {
		return nil, err
	}
	defer r.Close()
	const limit = 64 << 20
	png, err := io.ReadAll(io.LimitReader(r, limit+1))
	if err != nil {
		return nil, err
	}
	if len(png) > limit || !bytes.HasPrefix(png, []byte("\x89PNG\r\n\x1a\n")) {
		return nil, errors.New("invalid PNG screenshot from VMPal")
	}
	return png, nil
}

// Tree returns the screen and accessible windows and elements supplied by the guest.
func (c Computer) Tree(ctx context.Context) (map[string]any, error) {
	if err := c.available(); err != nil {
		return nil, err
	}
	var tree map[string]any
	err := c.box.call(ctx, "POST", "/computer", nil, map[string]string{"action": "tree"}, &tree, false)
	return tree, err
}

func (c Computer) input(ctx context.Context, request map[string]any) error {
	if err := c.available(); err != nil {
		return err
	}
	// Input has side effects. Never replay a click or keystroke after a lost reply.
	var result struct {
		OK bool `json:"ok"`
	}
	if err := c.box.call(ctx, "POST", "/computer", nil, request, &result, false); err != nil {
		return err
	}
	if !result.OK {
		return errors.New("VMPal could not apply the input")
	}
	return nil
}

// Click clicks at the given screenshot pixel.
func (c Computer) Click(ctx context.Context, x, y int) error {
	return c.input(ctx, map[string]any{"action": "click", "x": x, "y": y})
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
