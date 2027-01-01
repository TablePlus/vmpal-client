package vmpal

import (
	"bufio"
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"
)

const waitSeconds = 25

// CreateOptions controls a Linux sandbox. A zero value starts it offline,
// tied to this program on a native engine. Keep disables the native hold.
// Settings and Fleet always rely on their own idle and lifetime limits.
type CreateOptions struct {
	// These options require a Settings or Fleet client key. Volumes are local only.
	Persistent      bool              `json:"-"`
	IdempotencyKey  string            `json:"-"` // Up to 512 visible ASCII bytes. Empty generates a new key.
	WakeOnRequest   bool              `json:"-"`
	OnTimeout       string            `json:"-"` // "stop", "pause" or "delete".
	OnIdleTimeout   string            `json:"-"`
	Volumes         []VolumeMount     `json:"-"`
	Env             map[string]string `json:"-"`
	Labels          map[string]string `json:"-"`
	User            string            `json:"-"`
	AllowDomains    []string          `json:"-"` // Allow HTTP(S) to these domains only. Requires a client key.
	Secrets         []string          `json:"-"` // Host variable names only. Requires AllowDomains.
	Name            string            `json:"name,omitempty"`
	Platform        string            `json:"platform,omitempty"`
	Network         string            `json:"network"`
	CPUs            int               `json:"cpus,omitempty"`
	MemoryMB        int               `json:"memoryMB,omitempty"`
	DiskGB          int               `json:"diskGB,omitempty"`
	IdleSeconds     int               `json:"idleSeconds,omitempty"`
	LifetimeSeconds int               `json:"lifetimeSeconds,omitempty"`
	Keep            bool              `json:"-"`
	NoWait          bool              `json:"-"` // Return once accepted. Call Wait before using the sandbox.
	Timeout         time.Duration     `json:"-"` // Maximum startup wait. Defaults to ten minutes.
	CapacityRetry   time.Duration     `json:"-"` // Retry window after a capacity refusal. Settings or Fleet only. Zero disables it.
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
	Persistent      bool              `json:"persistent,omitempty"`
	WakeOnRequest   bool              `json:"wakeOnRequest,omitempty"`
	OnTimeout       string            `json:"onTimeout,omitempty"`
	OnIdleTimeout   string            `json:"onIdleTimeout,omitempty"`
	Labels          map[string]string `json:"labels,omitempty"`
	User            string            `json:"user,omitempty"`
	Class           string            `json:"class,omitempty"`
	Guest           string            `json:"guest,omitempty"`
	ImageID         string            `json:"imageID,omitempty"`
	Workspace       string            `json:"workspace,omitempty"`
	Created         string            `json:"created,omitempty"`
	Ended           string            `json:"ended,omitempty"`
	Hold            bool              `json:"hold,omitempty"`
	RunningCommands int               `json:"runningCommands"`
	Commands        []Job             `json:"commands,omitempty"`
	ID              string            `json:"id"`
	Name            string            `json:"name,omitempty"`
	Image           string            `json:"image"`
	State           string            `json:"state"`
	Status          string            `json:"status,omitempty"` // Detailed status from a Settings or Fleet client.
	Error           string            `json:"error,omitempty"`
	EndReason       string            `json:"endReason,omitempty"`
	Network         string            `json:"network,omitempty"`
	Platform        string            `json:"platform,omitempty"`
	CPUs            int               `json:"cpus,omitempty"`
	MemoryMB        int               `json:"memoryMB,omitempty"`
	DiskGB          int               `json:"diskGB,omitempty"`
	IdleSeconds     int               `json:"idleSeconds,omitempty"`
	LifetimeSeconds int               `json:"lifetimeSeconds,omitempty"`
}

// Sandbox refers to one VM. Call Delete when finished, even after a failed command.
type Sandbox struct {
	Computer  Computer // Desktop controls for a VM clone or a Linux image after StartDesktop.
	toolbox   string   // Set for client-key Linux sandboxes only.
	ID        string
	client    *Client
	release   context.CancelFunc
	buildLogs string // Snapshot at CreateFromBuild, independent of the client history.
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
	if s.toolbox != "" {
		return s.toolboxFile(ctx, path, body)
	}
	base, err := sandboxPath(s.ID)
	if err != nil {
		return nil, err
	}
	return s.client.open(ctx, method, base+"/"+resource, url.Values{"path": {path}}, nil, body)
}

func (c *Client) validateCreate(o CreateOptions) (*networkPolicy, error) {
	if o.IdempotencyKey != "" {
		if !c.keyed {
			return nil, errors.New("IdempotencyKey for an image requires a Settings or Fleet client key")
		}
		if !imageKey.MatchString(o.IdempotencyKey) {
			return nil, errors.New("IdempotencyKey must contain at most 512 visible ASCII bytes without whitespace")
		}
	}
	policy, err := c.policy(o.Network, o.AllowDomains, o.Secrets)
	if err != nil {
		return nil, err
	}
	if err := o.validateLifecycle(c.keyed); err != nil {
		return nil, err
	}
	return policy, c.validateCapacityRetry(o.CapacityRetry)
}

// Create waits for the image and VM to become ready. A failed startup is
// cleaned up even if the caller's context has already expired.
func (c *Client) Create(ctx context.Context, image string, opts *CreateOptions) (*Sandbox, error) {
	var o CreateOptions
	if opts != nil {
		o = *opts
	}
	client, err := c.configured()
	if err != nil {
		return nil, err
	}
	policy, err := client.validateCreate(o)
	if err != nil {
		return nil, err
	}
	if client.keyed {
		return client.createImage(ctx, image, o, policy)
	}
	if o.Network == "" {
		o.Network = "off"
	}
	req := struct {
		CreateOptions
		Image string `json:"image"`
		Hold  bool   `json:"hold"`
	}{o, image, !o.Keep}
	return client.create(ctx, "/sandboxes", req, o.Timeout, o.CapacityRetry, !o.Keep, false, o.NoWait)
}

// CloneOptions selects a VM and a destination on its host. Empty locations
// use the host's normal lookup and placement rules.
type CloneOptions struct {
	IdempotencyKey string        `json:"idempotency_key"`          // UUID. Empty generates a new UUID.
	NoWait         bool          `json:"-"`                        // Return once accepted. Call Wait before using the clone.
	AllowDomains   []string      `json:"-"`                        // Allow HTTP(S) to these domains only. Requires a client key.
	Secrets        []string      `json:"-"`                        // Host variable names only. Requires AllowDomains.
	SourceLocation string        `json:"sourceLocation,omitempty"` // Folder containing the source VM.
	Location       string        `json:"location,omitempty"`       // Destination folder for the clone.
	Computer       string        `json:"computer,omitempty"`       // Fleet computer to run on.
	Timeout        time.Duration `json:"-"`                        // Startup wait. Defaults to ten minutes.
	CapacityRetry  time.Duration `json:"-"`                        // Retry window after a capacity refusal. Settings or Fleet only.
}

// CreateFromVM clones an approved VM on a Mac, Windows or Linux host.
// Shut down the source on Windows. Only Mac hosts allow network access for clones.
// Set VMPAL_V1_API_URL and VMPAL_API_KEY together for a local client or Fleet.
// The clone has no hold. Delete it when finished or let its idle limit expire.
func (c *Client) CreateFromVM(ctx context.Context, vm string, opts *CloneOptions) (*Sandbox, error) {
	if strings.TrimSpace(vm) == "" {
		return nil, errors.New("specify a VM name, ID or .vmpal path")
	}
	client, err := c.configured()
	if err != nil {
		return nil, err
	}
	var o CloneOptions
	if opts != nil {
		o = *opts
	}
	if o.IdempotencyKey == "" {
		o.IdempotencyKey = newUUID()
	} else if !fleetUUID.MatchString(o.IdempotencyKey) {
		return nil, errors.New("IdempotencyKey for a VM clone must be a UUID")
	}
	policy, err := client.policy("", o.AllowDomains, o.Secrets)
	if err != nil {
		return nil, err
	}
	req := struct {
		CloneOptions
		Network  *networkPolicy `json:"network_policy,omitempty"`
		Bindings []string       `json:"secrets,omitempty"`
		VM       string         `json:"vm"`
	}{o, policy, o.Secrets, vm}
	return client.create(ctx, "/sandboxes/from-vm", req, o.Timeout, o.CapacityRetry, false, true, o.NoWait)
}

func newUUID() string {
	var id [16]byte
	rand.Read(id[:])
	id[6] = id[6]&0x0f | 0x40
	id[8] = id[8]&0x3f | 0x80
	return fmt.Sprintf("%x-%x-%x-%x-%x", id[:4], id[4:6], id[6:8], id[8:10], id[10:])
}

func (c *Client) create(ctx context.Context, route string, req any, timeout, capacityRetry time.Duration, held, retry, noWait bool) (*Sandbox, error) {
	if timeout <= 0 {
		timeout = 10 * time.Minute
	}
	ready, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	info, err := c.submitCreate(ready, route, req, capacityRetry, retry)
	if err != nil {
		return nil, err
	}
	path, err := sandboxPath(info.ID)
	if err != nil {
		return nil, err
	}
	box := c.sandbox(info.ID, route == "/sandboxes/from-vm")
	if held {
		hold, release := context.WithCancel(context.Background())
		box.release = release
		go c.hold(hold, path+"/hold")
	}
	if noWait && info.State == "creating" {
		return box, nil
	}
	for info.State == "creating" {
		q := url.Values{"wait": {strconv.Itoa(waitSeconds)}}
		if box.toolbox != "" {
			deadline, _ := ready.Deadline()
			ms := max(int64(0), min(int64(waitSeconds*1000), time.Until(deadline).Milliseconds()-250))
			q = url.Values{"wait": {"running"}, "timeout_ms": {strconv.FormatInt(ms, 10)}}
		}
		info, err = c.fetchInfo(ready, "GET", path, q, nil, true)
		if err == nil && info.ID != box.ID {
			err = errors.New("VMPal returned a different sandbox ID")
		}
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
		err = fmt.Errorf("sandbox wasn't ready after %g seconds: %w", timeout.Seconds(), err)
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
	client, err := c.configured()
	if err != nil {
		return nil, err
	}
	var info *Info
	if client.keyed {
		info, err = client.find(ctx, name)
	} else {
		info, err = client.sandbox(name, false).Info(ctx)
	}
	if err != nil {
		return nil, err
	}
	if _, err = sandboxPath(info.ID); err != nil {
		return nil, err
	}
	return client.sandbox(info.ID, info.Class == "vm" || strings.HasPrefix(info.ID, "vm_")), nil
}

func (c *Client) sandbox(id string, clone bool) *Sandbox {
	s := &Sandbox{client: c, ID: id}
	if clone || c.keyed && linuxDesktopID.MatchString(id) {
		s.Computer = Computer{box: s, session: newUUID(), history: &desktopHistory{}}
	}
	if !clone && c.keyed {
		s.toolbox = "/toolbox/" + url.PathEscape(id)
	}
	return s
}

// List returns the sandboxes and VM clones visible to this client.
func (c *Client) List(ctx context.Context) ([]Info, error) {
	client, err := c.configured()
	if err != nil {
		return nil, err
	}
	return client.list(ctx)
}

func (client *Client) list(ctx context.Context) ([]Info, error) {
	list := []Info{}
	query := url.Values{}
	seen := map[string]bool{}
	for {
		var data json.RawMessage
		if err := client.call(ctx, "GET", "/sandboxes", query, nil, &data, true); err != nil {
			return nil, err
		}
		var page struct {
			Sandboxes []json.RawMessage `json:"sandboxes"`
			Next      string            `json:"next_cursor"`
		}
		// Native responses are arrays. Both native and paginated responses
		// need the same per-item normalization of image and user fields.
		if len(data) > 0 && data[0] == '[' {
			if err := json.Unmarshal(data, &page.Sandboxes); err != nil {
				return nil, err
			}
		} else if err := json.Unmarshal(data, &page); err != nil {
			return nil, err
		}
		for _, item := range page.Sandboxes {
			info, err := decodeInfo(item)
			if err != nil {
				return nil, err
			}
			list = append(list, info)
		}
		if page.Next == "" {
			return list, nil
		}
		if seen[page.Next] {
			return nil, errors.New("VMPal returned a repeated sandbox list cursor")
		}
		seen[page.Next] = true
		query.Set("cursor", page.Next)
	}
}

// Info returns the current state and command history.
func (s *Sandbox) Info(ctx context.Context) (*Info, error) {
	path, err := sandboxPath(s.ID)
	if err != nil {
		return nil, err
	}
	return s.client.fetchInfo(ctx, "GET", path, nil, nil, true)
}

// Delete stops all commands and removes the sandbox's files. Repeated calls are safe.
// For Settings and Fleet it waits up to a minute, bounded by ctx, for deletion
// to finish so an attached disk can be reused. Canceling the wait does not undo deletion.
func (s *Sandbox) Delete(ctx context.Context) error {
	if s.release != nil {
		defer s.release()
	}
	path, err := sandboxPath(s.ID)
	if err != nil {
		return err
	}
	if s.client.keyed {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, time.Minute)
		defer cancel()
	}
	code, data, err := s.client.callRaw(ctx, "DELETE", path, nil, nil, true)
	if err == nil && s.client.keyed {
		var reply struct {
			ID     *string
			Status string
		}
		if len(data) != 0 {
			if err := json.Unmarshal(data, &reply); err != nil {
				return err
			}
			if reply.ID != nil && *reply.ID != s.ID {
				return errors.New("VMPal accepted deletion for a different sandbox ID")
			}
		}
		if code == http.StatusAccepted || reply.Status == "deleting" {
			err = s.waitFor(ctx, "deleted")
		}
	}
	if hasStatus(err, http.StatusNotFound) || hasStatus(err, http.StatusGone) {
		return nil
	}
	return err
}
