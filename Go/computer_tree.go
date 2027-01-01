package vmpal

import (
	"context"
	"errors"
	"slices"
	"strings"
	"time"
)

// DisplayInfo describes the guest screen in screenshot pixels.
type DisplayInfo struct {
	Width  int `json:"width"`
	Height int `json:"height"`
}

// Window is a guest window in the accessibility tree. Box, when present,
// contains the left, top, right and bottom edges in screenshot pixels.
type Window struct {
	ID       string    `json:"id"`
	App      string    `json:"app"`
	Title    string    `json:"title"`
	Kind     string    `json:"kind,omitempty"`
	Box      []int     `json:"box,omitempty"`
	Flags    []string  `json:"flags,omitempty"`
	URL      string    `json:"url,omitempty"`
	More     []string  `json:"more,omitempty"`
	Gap      string    `json:"gap,omitempty"`
	Cut      bool      `json:"cut,omitempty"`
	Elements []Element `json:"elements,omitempty"`
}

// Element describes an accessible control. X and Y are its center in
// screenshot pixels. Use Ref with the same Computer handle that read it.
type Element struct {
	Ref     string   `json:"ref"`
	Role    string   `json:"role"`
	Name    string   `json:"name,omitempty"`
	Text    string   `json:"text,omitempty"`
	Value   string   `json:"value,omitempty"`
	X       int      `json:"x"`
	Y       int      `json:"y"`
	Width   int      `json:"width"`
	Height  int      `json:"height"`
	States  []string `json:"states,omitempty"`
	Actions []string `json:"actions,omitempty"`
	URL     string   `json:"url,omitempty"`
}

// Display returns the screen size reported by the guest's accessibility tree.
func (c Computer) Display(ctx context.Context) (display *DisplayInfo, err error) {
	defer c.history.record("tree", time.Now(), &err)
	var tree struct{ Screen DisplayInfo }
	if err := c.call(ctx, map[string]any{"action": "tree"}, &tree); err != nil {
		return nil, err
	}
	if tree.Screen.Width <= 0 || tree.Screen.Height <= 0 {
		return nil, errors.New("invalid screen size from VMPal")
	}
	return &tree.Screen, nil
}

type desktopElements struct {
	Prompt  struct{ Elements []Element }
	Windows []Window
	Shell   []Element
}

func (c Computer) elements(ctx context.Context) (elements *desktopElements, err error) {
	defer c.history.record("tree", time.Now(), &err)
	var tree desktopElements
	if err := c.call(ctx, map[string]any{"action": "tree"}, &tree); err != nil {
		return nil, err
	}
	if tree.Windows == nil {
		return nil, errors.New("missing window list from VMPal")
	}
	return &tree, nil
}

// Windows returns the guest windows from front to back.
func (c Computer) Windows(ctx context.Context) ([]Window, error) {
	tree, err := c.elements(ctx)
	if err != nil {
		return nil, err
	}
	return tree.Windows, nil
}

// FindOptions combines all nonempty filters. Names, roles and states are
// case-insensitive. WindowID is opaque and must match a window ID exactly.
type FindOptions struct {
	Name     string // Exact name.
	Role     string
	Contains string // Substring of the name.
	State    string // One state, such as "focused" or "editable".
	WindowID string // Restrict the search to this window, excluding prompts and the shell.
}

// Find reads a fresh tree and returns matching elements from the prompt,
// windows and desktop shell, in that order. Pass nil for all elements.
func (c Computer) Find(ctx context.Context, opts *FindOptions) ([]Element, error) {
	var o FindOptions
	if opts != nil {
		o = *opts
	}
	for _, filter := range []string{o.Name, o.Role, o.Contains, o.State, o.WindowID} {
		if filter != "" && strings.TrimSpace(filter) == "" {
			return nil, errors.New("element filters cannot contain only whitespace")
		}
	}
	tree, err := c.elements(ctx)
	if err != nil {
		return nil, err
	}
	matches := []Element{}
	substring := strings.ToLower(o.Contains)
	stateMatches := func(state string) bool { return strings.EqualFold(state, o.State) }
	collect := func(elements []Element) {
		for _, e := range elements {
			if strings.TrimSpace(e.Ref) != "" && (o.Name == "" || strings.EqualFold(e.Name, o.Name)) &&
				(o.Role == "" || strings.EqualFold(e.Role, o.Role)) &&
				(substring == "" || strings.Contains(strings.ToLower(e.Name), substring)) &&
				(o.State == "" || slices.ContainsFunc(e.States, stateMatches)) {
				matches = append(matches, e)
			}
		}
	}
	if o.WindowID == "" {
		collect(tree.Prompt.Elements)
	}
	for _, window := range tree.Windows {
		if o.WindowID == "" || o.WindowID == window.ID {
			collect(window.Elements)
		}
	}
	if o.WindowID == "" {
		collect(tree.Shell)
	}
	return matches, nil
}

// ClickElement clicks the element identified by a reference from Find or Tree.
func (c Computer) ClickElement(ctx context.Context, ref string) error {
	if strings.TrimSpace(ref) == "" {
		return errors.New("specify an element reference")
	}
	return c.input(ctx, map[string]any{"action": "clickElement", "ref": ref})
}

// ClickText clicks a uniquely named element. The guest rejects ambiguous names.
func (c Computer) ClickText(ctx context.Context, name string) error {
	if strings.TrimSpace(name) == "" {
		return errors.New("specify an element name")
	}
	return c.input(ctx, map[string]any{"action": "clickElement", "name": name})
}

// Focus gives keyboard focus to an editable, non-password field.
func (c Computer) Focus(ctx context.Context, ref string) error {
	if strings.TrimSpace(ref) == "" {
		return errors.New("specify an element reference")
	}
	return c.input(ctx, map[string]any{"action": "focus", "ref": ref})
}

// SetValue replaces an editable, non-password field's value after confirming
// focus. Pass a single line of up to 5000 characters or "" to clear the field.
func (c Computer) SetValue(ctx context.Context, ref, value string) error {
	if strings.TrimSpace(ref) == "" {
		return errors.New("specify an element reference")
	}
	return c.input(ctx, map[string]any{"action": "setValue", "ref": ref, "value": value})
}
