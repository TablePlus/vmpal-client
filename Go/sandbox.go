package vmpal

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"net/url"
	"strconv"
	"strings"
	"time"
)

const waitSeconds = 25

// CreateOptions controls a Linux sandbox. A zero value starts it offline,
// tied to the life of this program. Keep lets it outlive the program.
type CreateOptions struct {
	Name            string        `json:"name,omitempty"`
	Platform        string        `json:"platform,omitempty"`
	Network         string        `json:"network"`
	CPUs            int           `json:"cpus,omitempty"`
	MemoryMB        int           `json:"memoryMB,omitempty"`
	DiskGB          int           `json:"diskGB,omitempty"`
	IdleSeconds     int           `json:"idleSeconds,omitempty"`
	LifetimeSeconds int           `json:"lifetimeSeconds,omitempty"`
	Keep            bool          `json:"-"`
	Timeout         time.Duration `json:"-"` // Maximum startup wait. Defaults to ten minutes.
}

// Job describes one command in an Info response.
type Job struct {
	JobID           string   `json:"jobId"`
	Command         []string `json:"command"`
	State           string   `json:"state"`
	ExitCode        *int     `json:"exitCode,omitempty"`
	Reason          string   `json:"reason,omitempty"`
	DurationSeconds float64  `json:"durationSeconds,omitempty"`
}

// Info is the engine's view of a sandbox.
type Info struct {
	ImageID         string `json:"imageID,omitempty"`
	Workspace       string `json:"workspace,omitempty"`
	Created         string `json:"created,omitempty"`
	Ended           string `json:"ended,omitempty"`
	Hold            bool   `json:"hold,omitempty"`
	RunningCommands int    `json:"runningCommands"`
	Commands        []Job  `json:"commands,omitempty"`
	ID              string `json:"id"`
	Name            string `json:"name,omitempty"`
	Image           string `json:"image"`
	State           string `json:"state"`
	Error           string `json:"error,omitempty"`
	EndReason       string `json:"endReason,omitempty"`
	Network         string `json:"network,omitempty"`
	Platform        string `json:"platform,omitempty"`
	CPUs            int    `json:"cpus,omitempty"`
	MemoryMB        int    `json:"memoryMB,omitempty"`
	DiskGB          int    `json:"diskGB,omitempty"`
	IdleSeconds     int    `json:"idleSeconds,omitempty"`
	LifetimeSeconds int    `json:"lifetimeSeconds,omitempty"`
}

// Sandbox refers to one VM. Call Delete when finished, even after a failed command.
type Sandbox struct {
	ID      string
	client  *Client
	release context.CancelFunc
}

func sandboxPath(id string) (string, error) {
	if id == "" || id == "." || id == ".." || strings.ContainsAny(id, "/\r\n") {
		return "", errors.New("invalid sandbox ID or name")
	}
	return "/sandboxes/" + url.PathEscape(id), nil
}

func (s *Sandbox) call(ctx context.Context, method, suffix string, q url.Values, body, out any, retry bool) error {
	path, err := sandboxPath(s.ID)
	if err != nil {
		return err
	}
	return s.client.call(ctx, method, path+suffix, q, body, out, retry)
}

func (s *Sandbox) transfer(ctx context.Context, method, resource, path string, body io.Reader) (io.ReadCloser, error) {
	base, err := sandboxPath(s.ID)
	if err != nil {
		return nil, err
	}
	return s.client.open(ctx, method, base+"/"+resource, url.Values{"path": {path}}, nil, body)
}

// Create waits for the image and VM to become ready. A failed startup is
// cleaned up even if the caller's context has already expired.
func (c *Client) Create(ctx context.Context, image string, opts *CreateOptions) (*Sandbox, error) {
	var o CreateOptions
	if opts != nil {
		o = *opts
	}
	if o.Network == "" {
		o.Network = "off"
	}
	if o.Timeout <= 0 {
		o.Timeout = 10 * time.Minute
	}
	req := struct {
		CreateOptions
		Image string `json:"image"`
		Hold  bool   `json:"hold"`
	}{o, image, !o.Keep}
	ready, cancel := context.WithTimeout(ctx, o.Timeout)
	defer cancel()
	var info Info
	if err := c.call(ready, "POST", "/sandboxes", nil, req, &info, false); err != nil {
		return nil, err
	}
	path, err := sandboxPath(info.ID)
	if err != nil {
		return nil, err
	}
	box := &Sandbox{client: c, ID: info.ID}
	if !o.Keep {
		hold, release := context.WithCancel(context.Background())
		box.release = release
		go c.hold(hold, path+"/hold")
	}
	for info.State == "creating" {
		err = box.call(ready, "GET", "", url.Values{"wait": {strconv.Itoa(waitSeconds)}}, nil, &info, true)
		if err != nil {
			break
		}
	}
	if err == nil && info.State == "ready" {
		return box, nil
	}
	cleanup, stop := context.WithTimeout(context.Background(), 10*time.Second)
	defer stop()
	if errors.Is(err, context.DeadlineExceeded) && ctx.Err() == nil {
		err = fmt.Errorf("sandbox wasn't ready after %g seconds: %w", o.Timeout.Seconds(), err)
	}
	if err == nil {
		msg := info.Error
		if msg == "" {
			msg = info.EndReason
		}
		if msg == "" {
			msg = "sandbox state: " + info.State
		}
		err = &SandboxError{Message: msg}
	}
	return nil, errors.Join(err, box.Delete(cleanup))
}

// A hold outlives the context used to create the VM. Reconnect within the
// engine's grace period if a connection drops without an end event.
func (c *Client) hold(ctx context.Context, path string) {
	for ctx.Err() == nil {
		body, err := c.open(ctx, "GET", path, nil, nil, nil)
		var refusal *SandboxError
		if errors.As(err, &refusal) && refusal.Status >= 400 && refusal.Status < 500 {
			return
		}
		if err == nil {
			lines := bufio.NewScanner(body)
			for lines.Scan() {
				if strings.Contains(lines.Text(), "ended") {
					body.Close()
					return
				}
			}
			body.Close()
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(500 * time.Millisecond):
		}
	}
}

// Connect finds an existing sandbox by ID or name without starting a new hold.
func (c *Client) Connect(ctx context.Context, name string) (*Sandbox, error) {
	s := &Sandbox{client: c, ID: name}
	info, err := s.Info(ctx)
	if err != nil {
		return nil, err
	}
	if _, err = sandboxPath(info.ID); err != nil {
		return nil, err
	}
	s.ID = info.ID
	return s, nil
}

// List returns the sandboxes visible to this client, including recently ended ones.
func (c *Client) List(ctx context.Context) ([]Info, error) {
	var list []Info
	err := c.call(ctx, "GET", "/sandboxes", nil, nil, &list, true)
	return list, err
}

// Info returns the current state and command history.
func (s *Sandbox) Info(ctx context.Context) (*Info, error) {
	var info Info
	if err := s.call(ctx, "GET", "", nil, nil, &info, true); err != nil {
		return nil, err
	}
	return &info, nil
}

// Delete stops all commands and removes the sandbox's files. Repeated calls are safe.
func (s *Sandbox) Delete(ctx context.Context) error {
	if s.release != nil {
		defer s.release()
	}
	err := s.call(ctx, "DELETE", "", nil, nil, nil, true)
	var refusal *SandboxError
	if errors.As(err, &refusal) && (refusal.Status == 404 || refusal.Status == 410) {
		return nil
	}
	return err
}
