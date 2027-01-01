package vmpal

import (
	"context"
	"errors"
	"strings"
	"time"
	"unicode"
	"unicode/utf16"
	"unicode/utf8"
)

// ElementOptions narrows a name to a specific role and sets the time to wait
// for a unique, actionable control. Zero uses the default of 10 seconds.
type ElementOptions struct {
	Role    string
	Timeout time.Duration // 1 to 30000 whole milliseconds.
}

// TextWaitOptions controls how long to wait and whether the text should disappear.
type TextWaitOptions struct {
	Gone    bool
	Timeout time.Duration // 1 to 30000 whole milliseconds. Zero defaults to 10 seconds.
}

const defaultComputerWait = 10 * time.Second

func waitRequest(action string, timeout time.Duration) (map[string]any, error) {
	if timeout < time.Millisecond || timeout > 30*time.Second || timeout%time.Millisecond != 0 {
		return nil, errors.New("provide a desktop timeout of 1 to 30000 whole milliseconds")
	}
	return map[string]any{"action": action, "timeoutMs": timeout.Milliseconds()}, nil
}

func elementRequest(action, name string, options []ElementOptions) (map[string]any, error) {
	var o ElementOptions
	if len(options) > 1 {
		return nil, errors.New("provide at most one set of element options")
	}
	if len(options) == 1 {
		o = options[0]
	}
	if !utf8.ValidString(name) || strings.TrimSpace(name) == "" || len(name) > 4096 {
		return nil, errors.New("specify a nonempty element name of at most 4096 UTF-8 bytes")
	}
	if o.Timeout == 0 {
		o.Timeout = defaultComputerWait
	}
	request, err := waitRequest(action, o.Timeout)
	if err != nil {
		return nil, err
	}
	request["name"] = name
	if o.Role != "" {
		if !utf8.ValidString(o.Role) || strings.TrimSpace(o.Role) == "" || len(o.Role) > 4096 {
			return nil, errors.New("specify a nonempty element role of at most 4096 UTF-8 bytes")
		}
		request["role"] = o.Role
	}
	return request, nil
}

// WaitForElement waits on the host for a unique actionable element by name.
// Use the returned Ref on this same Computer.
func (c Computer) WaitForElement(ctx context.Context, name string, options ...ElementOptions) (element *Element, err error) {
	request, err := elementRequest("waitForElement", name, options)
	if err != nil {
		return nil, err
	}
	defer c.history.record("waitForElement", time.Now(), &err)
	var response struct {
		OK      bool    `json:"ok"`
		Element Element `json:"element"`
	}
	if err := c.call(ctx, request, &response); err != nil {
		return nil, err
	}
	e := &response.Element
	if !response.OK || strings.TrimSpace(e.Ref) == "" || strings.TrimSpace(e.Role) == "" {
		return nil, errors.New("invalid element from VMPal")
	}
	return e, nil
}

// SmartClick waits for a unique actionable element by name and clicks it once.
// A lost reply can mean the click already happened. Inspect the UI before retrying.
func (c Computer) SmartClick(ctx context.Context, name string, options ...ElementOptions) error {
	request, err := elementRequest("smartClick", name, options)
	if err != nil {
		return err
	}
	return c.input(ctx, request)
}

// Fill waits for an editable non-password field, replaces its contents and
// verifies the result using the guest's accessibility tree. Pass "" to clear.
// The tree clips long values. For more than 159 UTF-16 code units, use
// SetValue with a field reference if an unverified edit is acceptable.
// An error can mean the edit was made but could not be verified.
func (c Computer) Fill(ctx context.Context, name, value string, options ...ElementOptions) error {
	request, err := elementRequest("fill", name, options)
	if err != nil {
		return err
	}
	if !utf8.ValidString(value) {
		return errors.New("use valid UTF-8 for the field value")
	}
	units := 0
	for _, r := range value {
		if unicode.IsControl(r) || unicode.Is(unicode.Cf, r) || r == '\u2028' || r == '\u2029' {
			return errors.New("use a single line without control characters")
		}
		units += utf16.RuneLen(r)
		if units > 159 {
			return errors.New("Fill verifies at most 159 UTF-16 code units. Use SetValue for longer unverified edits")
		}
	}
	request["value"] = value
	return c.input(ctx, request)
}

// WaitForText waits for text to appear on the screen or, with Gone, to disappear.
func (c Computer) WaitForText(ctx context.Context, text string, options ...TextWaitOptions) error {
	if !utf8.ValidString(text) || strings.TrimSpace(text) == "" || utf8.RuneCountInString(text) > 200 {
		return errors.New("specify nonempty screen text of up to 200 characters")
	}
	var o TextWaitOptions
	if len(options) > 1 {
		return errors.New("provide at most one set of text wait options")
	}
	if len(options) == 1 {
		o = options[0]
	}
	if o.Timeout == 0 {
		o.Timeout = defaultComputerWait
	}
	request, err := waitRequest("waitForText", o.Timeout)
	if err != nil {
		return err
	}
	request["text"] = text
	if o.Gone {
		request["gone"] = true
	}
	return c.input(ctx, request)
}

// WaitForIdle waits for the guest's display to settle. The timeout defaults
// to 10 seconds. An explicit duration must be 1 to 30000 whole milliseconds.
func (c Computer) WaitForIdle(ctx context.Context, timeout ...time.Duration) error {
	d := defaultComputerWait
	if len(timeout) > 1 {
		return errors.New("provide at most one desktop timeout")
	}
	if len(timeout) == 1 {
		d = timeout[0]
	}
	request, err := waitRequest("waitForIdle", d)
	if err != nil {
		return err
	}
	return c.input(ctx, request)
}
