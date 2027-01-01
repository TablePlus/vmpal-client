package vmpal

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/url"
	"regexp"
	"strings"
	"time"
)

// Settings and Fleet serve the same image API. VM clones use native operations
// even on these endpoints. All calls stay on the configured origin.
type networkPolicy struct {
	BlockAll     bool     `json:"block_all"`
	AllowDomains []string `json:"allow_domains,omitempty"`
}

var variableName = regexp.MustCompile(`^[a-zA-Z_][a-zA-Z0-9_]*$`)
var imageKey = regexp.MustCompile(`^[!-~]{1,512}$`)

func (c *Client) policy(network string, domains, secrets []string) (*networkPolicy, error) {
	if network != "" && network != "off" && network != "internet" {
		return nil, errors.New("Network must be off or internet")
	}
	if len(domains) == 0 {
		if len(secrets) > 0 {
			return nil, errors.New("Secrets requires AllowDomains")
		}
		return nil, nil
	}
	if !c.keyed {
		return nil, errors.New("AllowDomains and Secrets require a local or Fleet client key. Set VMPAL_V1_API_URL and VMPAL_API_KEY")
	}
	if network == "internet" {
		return nil, errors.New("choose either Network internet or AllowDomains")
	}
	for _, domain := range domains {
		if strings.TrimSpace(domain) == "" {
			return nil, errors.New("AllowDomains must contain non-empty domain names")
		}
	}
	for _, name := range secrets {
		if !variableName.MatchString(name) {
			return nil, errors.New("Secrets must contain variable names only")
		}
	}
	return &networkPolicy{BlockAll: true, AllowDomains: domains}, nil
}

func (c *Client) createImage(ctx context.Context, image string, o CreateOptions, policy *networkPolicy) (*Sandbox, error) {
	if o.IdempotencyKey == "" {
		o.IdempotencyKey = rand.Text()
	}
	if o.Timeout <= 0 {
		o.Timeout = 10 * time.Minute
	}
	if o.IdleSeconds == 0 {
		o.IdleSeconds = 1800
	}
	if o.LifetimeSeconds == 0 {
		o.LifetimeSeconds = 43200
	}
	if o.Network != "internet" && policy == nil {
		policy = &networkPolicy{BlockAll: true}
	}
	body := struct {
		Image          string            `json:"image"`
		Name           string            `json:"name,omitempty"`
		Wait           int               `json:"wait_seconds"`
		Timeout        int64             `json:"create_timeout_seconds"`
		IdempotencyKey string            `json:"idempotency_key"`
		CPU            float64           `json:"cpu,omitempty"`
		Arch           string            `json:"cpu_arch,omitempty"`
		Memory         int               `json:"memory_mib,omitempty"`
		Disk           int64             `json:"disk_mib,omitempty"`
		Lifecycle      LifecyclePolicy   `json:"lifecycle_policy"`
		Persistent     bool              `json:"persistent,omitempty"`
		Volumes        []VolumeMount     `json:"volumes,omitempty"`
		Env            map[string]string `json:"env,omitempty"`
		Labels         map[string]string `json:"labels,omitempty"`
		User           string            `json:"user,omitempty"`
		Network        *networkPolicy    `json:"network_policy,omitempty"`
		Secrets        []string          `json:"secrets,omitempty"`
	}{
		Image: image, Name: o.Name, Timeout: int64(math.Ceil(o.Timeout.Seconds())), IdempotencyKey: o.IdempotencyKey,
		CPU: float64(o.CPUs) / 2, Arch: strings.TrimPrefix(o.Platform, "linux/"), Memory: o.MemoryMB, Disk: int64(o.DiskGB) * 1024,
		Lifecycle:  o.lifecyclePolicy(),
		Persistent: o.Persistent, Volumes: o.Volumes, Env: o.Env, Labels: o.Labels, User: o.User,
		Network: policy, Secrets: o.Secrets,
	}
	return c.create(ctx, "/sandboxes", body, o.Timeout, o.CapacityRetry, false, true, o.NoWait)
}

func (c *Client) fetchInfo(ctx context.Context, method, path string, q url.Values, body any, retry bool) (*Info, error) {
	var data json.RawMessage
	if err := c.call(ctx, method, path, q, body, &data, retry); err != nil {
		return nil, err
	}
	info, err := decodeInfo(data)
	return &info, err
}

// Decode both native responses (including clones) and image responses, where
// image is an object and resources use cores and MiB.
func decodeInfo(data json.RawMessage) (Info, error) {
	var raw struct {
		ID, Name, Class, State, Status, Error string
		User                                  json.RawMessage
		Persistent                            bool
		Labels                                map[string]string
		Image                                 json.RawMessage
		ImageRef                              string `json:"image_ref"`
		Created                               string `json:"created_at"`
		CPU                                   float64
		Memory                                int `json:"memory_mib"`
		Disk                                  int `json:"disk_mib"`
		Lifecycle                             struct {
			Wake          bool   `json:"wake_on_request"`
			OnTimeout     string `json:"on_timeout"`
			OnIdleTimeout string `json:"on_idle_timeout"`
			Idle          int    `json:"idle_expiry_seconds"`
			Timeout       int    `json:"timeout_seconds"`
		} `json:"lifecycle_policy"`
	}
	if err := json.Unmarshal(data, &raw); err != nil {
		return Info{}, err
	}
	if raw.State != "" || raw.Status == "" {
		// Native engines report a numeric user object. Shield the public
		// string field from the second decode and preserve the UID:GID.
		var native struct {
			Info
			User json.RawMessage `json:"user"`
		}
		if err := json.Unmarshal(data, &native); err != nil {
			return Info{}, err
		}
		if len(native.User) > 0 && native.User[0] == '{' {
			var ids struct{ UID, GID *uint32 }
			if err := json.Unmarshal(native.User, &ids); err != nil {
				return Info{}, err
			}
			if ids.UID != nil && ids.GID != nil {
				native.Info.User = fmt.Sprintf("%d:%d", *ids.UID, *ids.GID)
			}
		} else if len(native.User) > 0 {
			if err := json.Unmarshal(native.User, &native.Info.User); err != nil {
				return Info{}, err
			}
		}
		return native.Info, nil
	}
	info := Info{ID: raw.ID, Status: raw.Status, Name: raw.Name, Class: raw.Class, Image: raw.ImageRef, Created: raw.Created, Error: raw.Error,
		CPUs: int(raw.CPU * 2), MemoryMB: raw.Memory, DiskGB: raw.Disk / 1024, Network: "unknown",
		IdleSeconds: raw.Lifecycle.Idle, LifetimeSeconds: raw.Lifecycle.Timeout,
		Persistent: raw.Persistent, WakeOnRequest: raw.Lifecycle.Wake, OnTimeout: raw.Lifecycle.OnTimeout, OnIdleTimeout: raw.Lifecycle.OnIdleTimeout, Labels: raw.Labels}
	if len(raw.User) > 0 {
		if err := json.Unmarshal(raw.User, &info.User); err != nil {
			return Info{}, err
		}
	}
	if info.Image == "" && len(raw.Image) > 0 {
		var image struct{ Name, ID string }
		if err := json.Unmarshal(raw.Image, &image); err != nil {
			if err := json.Unmarshal(raw.Image, &info.Image); err != nil {
				return Info{}, err
			}
		} else {
			info.Image = image.Name
			if info.Image == "" {
				info.Image = image.ID
			}
		}
	}
	switch raw.Status {
	case "pending", "queued", "assigned", "booting":
		info.State = "creating"
	case "running":
		info.State = "ready"
	case "paused", "pausing", "stopped", "stopping":
		info.State = raw.Status
	case "deleted", "deleting":
		info.State = "deleted"
	default:
		info.State = "failed"
		if info.Error == "" {
			info.Error = "The sandbox is " + raw.Status + "."
		}
	}
	return info, nil
}

var apiID = regexp.MustCompile(`^[A-Za-z0-9_-]+$`)

func (c *Client) find(ctx context.Context, name string) (*Info, error) {
	if strings.TrimSpace(name) == "" {
		return nil, errors.New("specify a sandbox ID or name")
	}
	if apiID.MatchString(name) && name != "search" && name != "batch-wait" {
		info, err := c.sandbox(name, false).Info(ctx)
		var refusal *SandboxError
		if err == nil || !errors.As(err, &refusal) || (refusal.Status != 400 && refusal.Status != 404) {
			return info, err
		}
	}
	all, err := c.list(ctx)
	if err != nil {
		return nil, err
	}
	var match *Info
	for i := range all {
		if all[i].Name == name && all[i].State != "deleted" {
			if match != nil {
				return nil, &SandboxError{Status: 409, Message: "Several sandboxes have that name. Connect by ID instead."}
			}
			match = &all[i]
		}
	}
	if match == nil {
		return nil, &SandboxError{Status: 404, Message: fmt.Sprintf("No such sandbox: %s.", name)}
	}
	return match, nil
}
