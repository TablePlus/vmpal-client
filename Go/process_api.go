package vmpal

import (
	"context"
	"encoding/base64"
	"errors"
	"net/url"
	"strconv"
	"strings"
	"time"
)

// ProcessInfo is a snapshot of a toolbox process. Cursors are opaque strings.
type ProcessInfo struct {
	ID, Kind, State, Name, Tag, SessionID              string
	PID                                                int
	User, Cwd, Stdin, KeepLogs                         string
	Argv                                               []string
	ShellCommand, Shell, ResolvedShell, Code, Language string
	Login                                              *bool
	Terminal                                           *struct{ Cols, Rows int }
	TimeoutMs                                          int64
	CreatedAt, StartedAt, ExitedAt                     time.Time
	Reason, Signal                                     string
	ExitCode                                           *int
	TruncatedHead                                      bool
	FirstAvailableCursor, LastCursor                   string
}

// ProcessFrame carries one piece of output. Timestamp is in Unix milliseconds.
type ProcessFrame struct {
	Cursor, Channel, Data string
	Timestamp             int64
}

// ProcessLogs is one page. Pass NextCursor to Logs to read the next page.
type ProcessLogs struct {
	Frames                           []ProcessFrame
	NextCursor, FirstAvailableCursor string
	EOF, TruncatedHead               bool
}

type ProcessLogOptions struct {
	Cursor   string
	Limit    int    // number of frames
	Encoding string // "text" (default) or "base64"
}

type ProcessListOptions struct {
	Name, Tag, Kind, State, SessionID string
	PID                               int
}

type ProcessOptions struct {
	Name, Tag, Cwd, User string
	Env                  map[string]string
	Stdin                string        // "closed" (default) or "open" for Write and CloseStdin
	Timeout              time.Duration // zero leaves the process running
	KeepLogs             string        // "on_exit_ttl" (default), "until_cleanup" or "none"
}

type ProcessKillOptions struct {
	Signal        string // default SIGKILL
	EscalateAfter time.Duration
	EscalateTo    string // default SIGKILL when EscalateAfter is set
}

type ProcessKillAllOptions struct {
	Timeout time.Duration // how long to wait for the group to stop
}

type ShellSessionOptions struct {
	Name, Tag, Cwd, User, Shell string
	Login                       bool
	Env                         map[string]string
	Timeout                     time.Duration
}

// ShellCommandOptions uses the session's user, folder and environment.
type ShellCommandOptions struct {
	Name, Tag, Stdin, KeepLogs string
	Timeout                    time.Duration
}

// Processes manages commands in a Linux image with a Settings or Fleet key.
type Processes struct{ box *Sandbox }

func (s *Sandbox) Process() *Processes { return &Processes{box: s} }

func (m *Processes) base() (string, error) {
	if m.box.toolbox == "" {
		return "", errors.New("process management requires a Linux image with a VMPal Settings or Fleet key")
	}
	return m.box.toolbox + "/processes", nil
}

func (m *Processes) List(ctx context.Context, opts *ProcessListOptions) ([]ProcessInfo, error) {
	base, err := m.base()
	if err != nil {
		return nil, err
	}
	q := url.Values{}
	if opts != nil {
		for key, value := range map[string]string{"name": opts.Name, "tag": opts.Tag, "state": opts.State, "kind": opts.Kind, "sessionId": opts.SessionID} {
			if value != "" {
				q.Set(key, value)
			}
		}
		if opts.PID != 0 {
			q.Set("pid", strconv.Itoa(opts.PID))
		}
	}
	var result struct{ Items []ProcessInfo }
	if err = m.box.client.call(ctx, "GET", base, q, nil, &result, true); err != nil {
		return nil, err
	}
	if result.Items == nil {
		return nil, errors.New("invalid process list")
	}
	for _, item := range result.Items {
		if !apiID.MatchString(item.ID) {
			return nil, errors.New("invalid process ID")
		}
	}
	return result.Items, nil
}

func (m *Processes) Get(ctx context.Context, id string) (*ProcessInfo, error) {
	p, err := m.Connect(id)
	if err != nil {
		return nil, err
	}
	return p.Info(ctx)
}

// Connect restores a handle by ID without starting a new process or reading any output.
func (m *Processes) Connect(id string) (*ProcessHandle, error) {
	base, err := m.base()
	if err != nil {
		return nil, err
	}
	if !apiID.MatchString(id) {
		return nil, errors.New("invalid process ID")
	}
	return &ProcessHandle{ID: id, box: m.box, path: base + "/" + id}, nil
}

func (m *Processes) launch(ctx context.Context, body map[string]any, timeout time.Duration) (*ProcessHandle, error) {
	base, err := m.base()
	if err != nil {
		return nil, err
	}
	ms, err := toolboxTimeout(timeout)
	if err != nil {
		return nil, err
	}
	body["timeoutMs"] = ms
	if input, ok := body["stdin"].(string); ok {
		switch input {
		case "":
			body["stdin"] = "closed"
		case "open", "closed":
		default:
			return nil, errors.New("stdin must be open or closed")
		}
	}
	if cwd, ok := body["cwd"].(string); ok {
		if cwd == "" {
			cwd = "/workspace"
		}
		if body["cwd"], err = absolute(cwd); err != nil {
			return nil, err
		}
	}
	var started struct{ ID string }
	// The server cannot deduplicate launches, so never retry a dropped POST.
	if err = m.box.client.call(ctx, "POST", base, nil, body, &started, false); err != nil {
		return nil, err
	}
	return m.Connect(started.ID)
}

func (m *Processes) Start(ctx context.Context, argv []string, opts *ProcessOptions) (*ProcessHandle, error) {
	if len(argv) == 0 || argv[0] == "" {
		return nil, errors.New("a process needs a program")
	}
	var o ProcessOptions
	if opts != nil {
		o = *opts
	}
	return m.launch(ctx, map[string]any{"kind": "exec", "argv": argv, "name": o.Name, "tag": o.Tag, "cwd": o.Cwd, "user": o.User,
		"env": o.Env, "stdin": o.Stdin, "keepLogs": o.KeepLogs}, o.Timeout)
}

// KillAll kills matching process groups and returns their process IDs.
func (m *Processes) KillAll(ctx context.Context, tag string, opts *ProcessKillAllOptions) ([]string, error) {
	base, err := m.base()
	if err != nil {
		return nil, err
	}
	if strings.TrimSpace(tag) == "" {
		return nil, errors.New("a process tag is required")
	}
	body := map[string]any{"tag": tag}
	if opts != nil {
		if body["timeoutMs"], err = toolboxTimeout(opts.Timeout); err != nil {
			return nil, err
		}
	}
	var result struct{ ProcessIDs []string }
	if err = m.box.client.call(ctx, "POST", base+":kill", nil, body, &result, false); err != nil {
		return nil, err
	}
	return result.ProcessIDs, nil
}

// ProcessHandle addresses one process on the sandbox's original client.
type ProcessHandle struct {
	ID   string
	box  *Sandbox
	path string
}

func (p *ProcessHandle) Info(ctx context.Context) (*ProcessInfo, error) {
	var info ProcessInfo
	if err := p.box.client.call(ctx, "GET", p.path, nil, nil, &info, true); err != nil {
		return nil, err
	}
	if info.ID != p.ID {
		return nil, errors.New("unexpected process ID")
	}
	return &info, nil
}

// Logs returns immediately, even when the process has no output yet.
// An expired cursor resumes at the oldest available frame with TruncatedHead set.
func (p *ProcessHandle) Logs(ctx context.Context, opts *ProcessLogOptions) (*ProcessLogs, error) {
	var o ProcessLogOptions
	if opts != nil {
		o = *opts
	}
	if o.Cursor == "" {
		o.Cursor = "0"
	}
	if o.Encoding == "" {
		o.Encoding = "text"
	}
	if o.Limit < 0 || (o.Encoding != "text" && o.Encoding != "base64") {
		return nil, errors.New("invalid process log options")
	}
	page, err := p.box.client.toolboxLogs(ctx, p.path, o.Cursor, o.Encoding, o.Limit, false)
	if err != nil {
		return nil, err
	}
	if page.Frames == nil {
		return nil, errors.New("invalid process log page")
	}
	return &page, nil
}

// Wait reads retained stdout and stderr from the beginning, independently of Logs.
func (p *ProcessHandle) Wait(ctx context.Context) (*Result, error) {
	cmd := p.box.newCommand(nil, ExecOptions{}, p.ID, p.path)
	cmd.process = &toolboxProcess{cursor: "0"}
	return cmd.Wait(ctx)
}

func writeProcess(ctx context.Context, client *Client, path string, data []byte) error {
	body := map[string]string{"data": base64.StdEncoding.EncodeToString(data), "encoding": "base64"}
	return client.call(ctx, "POST", path+"/stdin", nil, body, nil, false)
}

func (p *ProcessHandle) Write(ctx context.Context, data []byte) error {
	return writeProcess(ctx, p.box.client, p.path, data)
}

func (p *ProcessHandle) CloseStdin(ctx context.Context) error {
	return p.box.client.call(ctx, "POST", p.path+"/stdin", nil, map[string]bool{"eof": true}, nil, false)
}

func (p *ProcessHandle) Kill(ctx context.Context, opts *ProcessKillOptions) error {
	var o ProcessKillOptions
	if opts != nil {
		o = *opts
	}
	if o.Signal == "" {
		o.Signal = "SIGKILL"
	}
	ms, err := toolboxTimeout(o.EscalateAfter)
	if err != nil {
		return err
	}
	body := map[string]any{"signal": o.Signal}
	if ms > 0 {
		body["escalateAfterMs"] = ms
		if o.EscalateTo != "" {
			body["escalateTo"] = o.EscalateTo
		}
	} else if o.EscalateTo != "" {
		return errors.New("escalation needs a positive delay")
	}
	return p.box.client.call(ctx, "POST", p.path+"/signals", nil, body, nil, false)
}

// Delete stops a running process and discards its record and logs.
func (p *ProcessHandle) Delete(ctx context.Context) error {
	return p.box.client.call(ctx, "DELETE", p.path, nil, nil, nil, false)
}

// ShellSession keeps its current directory and variables between commands.
type ShellSession struct{ *ProcessHandle }

func (m *Processes) CreateSession(ctx context.Context, opts *ShellSessionOptions) (*ShellSession, error) {
	var o ShellSessionOptions
	if opts != nil {
		o = *opts
	}
	p, err := m.launch(ctx, map[string]any{"kind": "session", "name": o.Name, "tag": o.Tag, "cwd": o.Cwd, "user": o.User, "env": o.Env,
		"shell": o.Shell, "login": o.Login}, o.Timeout)
	if err != nil {
		return nil, err
	}
	return &ShellSession{p}, nil
}

func (m *Processes) ConnectSession(id string) (*ShellSession, error) {
	p, err := m.Connect(id)
	if err != nil {
		return nil, err
	}
	return &ShellSession{p}, nil
}

// Get verifies the process is a shell session and returns its current status.
func (s *ShellSession) Get(ctx context.Context) (*ProcessInfo, error) {
	info, err := s.Info(ctx)
	if err != nil {
		return nil, err
	}
	if info.Kind != "session" {
		return nil, errors.New("this process is not a shell session")
	}
	return info, nil
}

// Delete verifies the kind before deleting a reconnected shell.
func (s *ShellSession) Delete(ctx context.Context) error {
	if _, err := s.Get(ctx); err != nil {
		return err
	}
	return s.ProcessHandle.Delete(ctx)
}

func (s *ShellSession) Start(ctx context.Context, script string, opts *ShellCommandOptions) (*ProcessHandle, error) {
	var o ShellCommandOptions
	if opts != nil {
		o = *opts
	}
	return s.box.Process().launch(ctx, map[string]any{"kind": "exec", "sessionId": s.ID, "shellCommand": script,
		"name": o.Name, "tag": o.Tag, "stdin": o.Stdin, "keepLogs": o.KeepLogs}, o.Timeout)
}

// Run starts a command with closed stdin and waits for its result.
func (s *ShellSession) Run(ctx context.Context, script string, opts *ShellCommandOptions) (*Result, error) {
	if opts != nil && opts.Stdin == "open" {
		return nil, errors.New("use Start to send interactive input")
	}
	p, err := s.Start(ctx, script, opts)
	if err != nil {
		return nil, err
	}
	return p.Wait(ctx)
}
