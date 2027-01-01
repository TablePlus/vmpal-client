package vmpal

import (
	"context"
	"encoding/base64"
	"errors"
	"net/url"
	"strconv"
	"time"
)

// PTYOptions starts an interactive shell by default. Argv runs a program
// directly instead. Zero dimensions default to 80x24 and zero Timeout leaves
// the terminal running until the program exits or the sandbox stops.
type PTYOptions struct {
	Argv       []string
	Cols, Rows int
	Cwd, User  string
	Env        map[string]string
	Timeout    time.Duration
}

// PTYChunk contains raw terminal bytes, including any escape sequences.
// The final chunk can have both Data and EOF. Truncated reports a gap before Data.
type PTYChunk struct {
	Data           []byte
	EOF, Truncated bool
}

// PTYExit describes the terminal process's exit, independent of unread output.
type PTYExit struct {
	Reason   string
	ExitCode *int
	Signal   string
}

// PTY is a terminal on a client-key Linux sandbox. Reads use one cursor.
// Writes, resizes, Wait and Cancel can run while Read waits for more data.
type PTY struct {
	ID      string
	client  *Client
	path    string
	reading chan struct{}
	cursor  string
	eof     bool
}

func ptyDimensions(cols, rows int) (map[string]int, error) {
	if cols < 1 || rows < 1 || cols > 65535 || rows > 65535 {
		return nil, errors.New("terminal columns and rows must be between 1 and 65535")
	}
	return map[string]int{"cols": cols, "rows": rows}, nil
}

func toolboxTimeout(timeout time.Duration) (int64, error) {
	if timeout < 0 {
		return 0, errors.New("timeout cannot be negative")
	}
	if timeout > 0 && timeout < time.Millisecond {
		return 1, nil
	}
	return timeout.Milliseconds(), nil
}

// StartPTY opens a terminal. The context controls startup only. Send "exit\n"
// to close a shell normally, or use Cancel to terminate the process.
func (s *Sandbox) StartPTY(ctx context.Context, opts *PTYOptions) (*PTY, error) {
	if s.toolbox == "" {
		return nil, errors.New("a PTY requires a Linux image and a VMPal Settings or Fleet client key")
	}
	var o PTYOptions
	if opts != nil {
		o = *opts
	}
	if o.Cols == 0 {
		o.Cols = 80
	}
	if o.Rows == 0 {
		o.Rows = 24
	}
	size, err := ptyDimensions(o.Cols, o.Rows)
	if err != nil {
		return nil, err
	}
	if o.Cwd == "" {
		o.Cwd = "/workspace"
	}
	cwd, err := absolute(o.Cwd)
	if err != nil {
		return nil, err
	}
	timeout, err := toolboxTimeout(o.Timeout)
	if err != nil {
		return nil, err
	}
	body := map[string]any{
		"kind": "pty", "stdin": "open", "terminal": size, "argv": o.Argv, "cwd": cwd,
		"user": o.User, "env": o.Env, "timeoutMs": timeout,
	}
	var status processStatus
	path := s.toolbox + "/processes"
	// Process creation has no idempotency key.
	if err := s.client.call(ctx, "POST", path, nil, body, &status, false); err != nil {
		return nil, err
	}
	if !apiID.MatchString(status.ID) {
		return nil, errors.New("invalid terminal process ID")
	}
	return &PTY{ID: status.ID, client: s.client, path: path + "/" + status.ID, reading: make(chan struct{}, 1), cursor: "0"}, nil
}

// A toolbox log is a ring. After a cursor expires, zero starts at the oldest
// frame still retained. Never deliver the same page twice.
func (c *Client) nextToolboxLogs(ctx context.Context, path, cursor, encoding string) (logPage, error) {
	query := url.Values{"cursor": {cursor}, "encoding": {encoding}}
	for {
		var page logPage
		err := c.call(ctx, "GET", path+"/logs", query, nil, &page, true)
		if hasStatus(err, 409) && query.Get("cursor") != "0" {
			query.Set("cursor", "0")
			continue
		}
		if err != nil {
			return page, err
		}
		if len(page.Frames) > 0 || page.EOF {
			prev, _ := strconv.ParseUint(cursor, 10, 64)
			next, parseErr := strconv.ParseUint(page.NextCursor, 10, 64)
			if parseErr != nil || next < prev || (next == prev && len(page.Frames) > 0) {
				return page, errors.New("invalid toolbox log cursor")
			}
			page.TruncatedHead = query.Get("cursor") == "0" && (cursor != "0" || page.TruncatedHead)
			return page, nil
		}
		select {
		case <-ctx.Done():
			return page, ctx.Err()
		case <-time.After(100 * time.Millisecond):
		}
	}
}

// Read waits for terminal output or EOF. A context timeout stops this read
// without affecting the terminal or discarding output.
func (p *PTY) Read(ctx context.Context) (*PTYChunk, error) {
	select {
	case p.reading <- struct{}{}:
		defer func() { <-p.reading }()
	case <-ctx.Done():
		return nil, ctx.Err()
	}
	if p.eof {
		return &PTYChunk{EOF: true}, nil
	}
	page, err := p.client.nextToolboxLogs(ctx, p.path, p.cursor, "base64")
	if err != nil {
		return nil, err
	}
	chunk := &PTYChunk{EOF: page.EOF, Truncated: page.TruncatedHead}
	for _, frame := range page.Frames {
		if frame.Channel != "pty" {
			return nil, errors.New("unexpected terminal log channel")
		}
		chunk.Data, err = base64.StdEncoding.AppendDecode(chunk.Data, []byte(frame.Data))
		if err != nil {
			return nil, errors.New("invalid terminal output encoding")
		}
	}
	p.cursor, p.eof = page.NextCursor, page.EOF
	return chunk, nil
}

// Write sends bytes exactly as supplied, including any line endings.
func (p *PTY) Write(ctx context.Context, data []byte) error {
	body := map[string]string{"data": base64.StdEncoding.EncodeToString(data), "encoding": "base64"}
	return p.client.call(ctx, "POST", p.path+"/stdin", nil, body, nil, false)
}

// Resize changes the terminal's dimensions in characters.
func (p *PTY) Resize(ctx context.Context, cols, rows int) error {
	size, err := ptyDimensions(cols, rows)
	if err != nil {
		return err
	}
	return p.client.call(ctx, "POST", p.path+"/resize", nil, size, nil, false)
}

// Wait leaves terminal output available to Read. If the context expires the
// process keeps running and Wait can be called again.
func (p *PTY) Wait(ctx context.Context) (*PTYExit, error) {
	query := url.Values{"timeoutMs": {strconv.Itoa(waitSeconds * 1000)}}
	for {
		var exit PTYExit
		if err := p.client.call(ctx, "GET", p.path+"/wait", query, nil, &exit, true); err != nil {
			return nil, err
		}
		if exit.Reason == "" {
			return nil, errors.New("missing terminal exit reason")
		}
		// timed_out can indicate either the wait limit or the process timeout.
		if exit.Reason != "timed_out" || exit.ExitCode != nil || exit.Signal != "" {
			return &exit, nil
		}
		var status processStatus
		if err := p.client.call(ctx, "GET", p.path, nil, nil, &status, true); err != nil {
			return nil, err
		}
		if status.State == "terminal" {
			return &PTYExit{Reason: status.Reason, ExitCode: status.ExitCode, Signal: status.Signal}, nil
		}
	}
}

// Cancel terminates the process without deleting its remaining output.
func (p *PTY) Cancel(ctx context.Context) error {
	err := p.client.call(ctx, "POST", p.path+"/signals", nil, map[string]string{"signal": "SIGKILL"}, nil, false)
	if hasStatus(err, 409) {
		return nil
	}
	return err
}
