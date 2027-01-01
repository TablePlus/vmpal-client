package vmpal

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"strings"
	"time"
)

// CodeSessionOptions configures a persistent interpreter. The image needs
// Python for python, Node.js for javascript and Node.js 22.13+ for typescript.
type CodeSessionOptions struct {
	Language string // python (default), javascript or typescript
	Cwd      string
	Env      map[string]string
}

// CodeSession describes an interpreter running inside the sandbox.
type CodeSession struct {
	ID              string
	Kernel          string
	Cwd             string
	Active          bool
	CreatedAt       time.Time
	KernelProcessID string
	ProcessIDs      []string
}

// CodeOptions selects a session or the shared interpreter for Language.
// A session keeps the working directory and environment of its first run.
type CodeOptions struct {
	Language  string
	SessionID string
	Isolated  bool // Use a fresh interpreter for this call only. Cannot be combined with SessionID.
	Cwd       string
	Env       map[string]string
	Timeout   time.Duration // defaults to ten minutes
}

// CodeOutput is a display or execute_result with its original MIME bundle.
// For example, Data["text/plain"] holds text and Data["image/png"] is base64.
type CodeOutput struct {
	Channel string
	Data    map[string]any
}

// CodeError retains the interpreter's error name, value and traceback.
type CodeError struct {
	EName     string
	EValue    string
	Traceback []string
}

// CodeResult retains all display and expression results in order. Guest errors
// are returned here, while API and transport errors are returned by RunCode.
type CodeResult struct {
	OK             bool
	ExitCode       *int
	Reason, Signal string
	SessionID      string
	Stdout, Stderr string
	Outputs        []CodeOutput
	Errors         []CodeError
	Truncated      bool
}

func (s *Sandbox) codeToolbox() error {
	if s.toolbox == "" {
		return errors.New("code execution requires a Linux image and a VMPal Settings or Fleet client key")
	}
	return nil
}

func codeSettings(language, cwd string, env map[string]string, shared bool) (map[string]any, error) {
	if language == "" && shared {
		language = "python"
	}
	switch language {
	case "", "python", "javascript", "typescript":
	default:
		return nil, errors.New("language must be python, javascript or typescript")
	}
	body := map[string]any{"env": env}
	if language != "" {
		body["language"] = language
	}
	if cwd != "" {
		folder, err := absolute(cwd)
		if err != nil {
			return nil, err
		}
		body["cwd"] = folder
	}
	return body, nil
}

// CreateCodeSession starts a separate interpreter. Pass its ID to RunCode to
// preserve state between calls and use DeleteCodeSession when done.
func (s *Sandbox) CreateCodeSession(ctx context.Context, opts *CodeSessionOptions) (*CodeSession, error) {
	if err := s.codeToolbox(); err != nil {
		return nil, err
	}
	var o CodeSessionOptions
	if opts != nil {
		o = *opts
	}
	body, err := codeSettings(o.Language, o.Cwd, o.Env, true)
	if err != nil {
		return nil, err
	}
	return s.createCodeSession(ctx, body)
}

func (s *Sandbox) createCodeSession(ctx context.Context, body map[string]any) (*CodeSession, error) {
	body["kernel"] = body["language"]
	delete(body, "language")
	var session CodeSession
	if err := s.client.call(ctx, "POST", s.toolbox+"/sessions", nil, body, &session, false); err != nil {
		return nil, err
	}
	if !apiID.MatchString(session.ID) {
		return nil, errors.New("invalid code session ID")
	}
	return &session, nil
}

// ListCodeSessions lists the sandbox's shared and explicit interpreters.
func (s *Sandbox) ListCodeSessions(ctx context.Context) ([]CodeSession, error) {
	if err := s.codeToolbox(); err != nil {
		return nil, err
	}
	var result struct{ Items []CodeSession }
	if err := s.client.call(ctx, "GET", s.toolbox+"/sessions", nil, nil, &result, true); err != nil {
		return nil, err
	}
	return result.Items, nil
}

// DeleteCodeSession stops the interpreter and discards its variables.
func (s *Sandbox) DeleteCodeSession(ctx context.Context, id string) error {
	if err := s.codeToolbox(); err != nil {
		return err
	}
	if id == "" || id == "." || id == ".." || strings.ContainsAny(id, "/\\\n\r\x00") {
		return errors.New("invalid code session ID")
	}
	return s.client.call(ctx, "DELETE", s.toolbox+"/sessions/"+url.PathEscape(id), nil, nil, nil, false)
}

// RunCode evaluates source in the selected interpreter. The default session
// is shared between runs of the same language in this sandbox. Isolated
// starts a temporary interpreter and deletes it even if ctx is canceled.
func (s *Sandbox) RunCode(ctx context.Context, code string, opts *CodeOptions) (result *CodeResult, err error) {
	if err := s.codeToolbox(); err != nil {
		return nil, err
	}
	var o CodeOptions
	if opts != nil {
		o = *opts
	}
	if o.Isolated && o.SessionID != "" {
		return nil, errors.New("Isolated cannot be combined with SessionID")
	}
	body, err := codeSettings(o.Language, o.Cwd, o.Env, o.SessionID == "")
	if err != nil {
		return nil, err
	}
	if o.Timeout == 0 {
		o.Timeout = 10 * time.Minute
	}
	timeout, err := toolboxTimeout(o.Timeout)
	if err != nil {
		return nil, err
	}
	if o.Isolated {
		session, createErr := s.createCodeSession(ctx, body)
		if createErr != nil {
			return nil, createErr
		}
		defer func() {
			cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 10*time.Second)
			defer cancel()
			if cleanupErr := s.DeleteCodeSession(cleanup, session.ID); cleanupErr != nil {
				err = errors.Join(err, fmt.Errorf("delete isolated code session: %w", cleanupErr))
			}
		}()
		o.SessionID = session.ID
		body = make(map[string]any)
	}
	body["kind"], body["code"], body["timeoutMs"] = "code", code, timeout
	if o.SessionID != "" {
		body["sessionId"] = o.SessionID
	}
	var initial struct {
		ID, SessionID string
	}
	path := s.toolbox + "/processes"
	if err := s.client.call(ctx, "POST", path, nil, body, &initial, false); err != nil {
		return nil, err
	}
	if !apiID.MatchString(initial.ID) {
		return nil, errors.New("invalid code process ID")
	}
	path += "/" + initial.ID
	result = &CodeResult{SessionID: initial.SessionID, Outputs: []CodeOutput{}, Errors: []CodeError{}}
	if err := result.collect(ctx, s.client, path); err != nil {
		// Interrupt this run, never the shared interpreter or a later run.
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 3*time.Second)
		defer cancel()
		_ = s.client.call(cleanup, "POST", path+"/signals", nil, map[string]string{"signal": "SIGINT"}, nil, false)
		return nil, err
	}
	return result, nil
}

func (r *CodeResult) collect(ctx context.Context, c *Client, path string) error {
	var stdout, stderr strings.Builder
	cursor := "0"
	for {
		page, err := c.nextToolboxLogs(ctx, path, cursor, "text")
		if err != nil {
			return err
		}
		r.Truncated = r.Truncated || page.TruncatedHead
		for _, frame := range page.Frames {
			switch frame.Channel {
			case "stdout":
				stdout.WriteString(frame.Data)
			case "stderr":
				stderr.WriteString(frame.Data)
			case "display", "execute_result":
				var output struct{ Data map[string]any }
				if err := json.Unmarshal([]byte(frame.Data), &output); err != nil || output.Data == nil {
					return errors.New("invalid interpreter output")
				}
				r.Outputs = append(r.Outputs, CodeOutput{Channel: frame.Channel, Data: output.Data})
			case "error":
				var failure CodeError
				if err := json.Unmarshal([]byte(frame.Data), &failure); err != nil || failure.EName == "" {
					return errors.New("invalid interpreter error")
				}
				r.Errors = append(r.Errors, failure)
			}
		}
		cursor = page.NextCursor
		if page.EOF {
			break
		}
	}
	var status processStatus
	if err := c.call(ctx, "GET", path, nil, nil, &status, true); err != nil {
		return err
	}
	if status.State != "terminal" {
		return errors.New("invalid code process status")
	}
	r.ExitCode, r.Reason, r.Signal = status.ExitCode, status.Reason, status.Signal
	r.OK = r.Reason == "exited" && r.ExitCode != nil && *r.ExitCode == 0 && len(r.Errors) == 0
	r.Stdout, r.Stderr = stdout.String(), stderr.String()
	return nil
}
