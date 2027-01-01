package vmpal

import (
	"archive/tar"
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"maps"
	"net"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"runtime"
	"slices"
	"strings"
	"sync/atomic"
	"time"
	"unicode"
	"unicode/utf8"
)

// BuildOptions provides an in-memory Dockerfile context for a local engine or an explicitly named Fleet build.
type BuildOptions struct {
	FleetName string             // Opt in to sending this build context to Fleet. Use a unique image name. Network must be off.
	Files     map[string][]byte  // Relative POSIX paths. No files are read from the working directory.
	Platform  string             // linux/arm64 or linux/amd64. Empty uses the engine default.
	Timeout   time.Duration      // Build timeout only. Defaults to ten minutes.
	OnLog     func(chunk string) // Called synchronously as build output arrives.
	Network   string             // "off" (default) or "internet" for build steps, independent of sandbox networking.
}

// BuildResult records one completed build. Logs can contain sensitive output.
type BuildResult struct {
	ID        string
	ImageID   string // Local sha256 digest or Fleet image ID. Empty on failure.
	Status    string // "ready" or "failed"
	Logs      string `json:"-"` // Most recent 64 KiB of UTF-8 build output.
	Truncated bool
	StartedAt time.Time
	Duration  time.Duration
}

// Keep potentially sensitive build output out of default formatting.
func (b BuildResult) String() string {
	return fmt.Sprintf("vmpal.BuildResult{ID: %q, Status: %q}", b.ID, b.Status)
}
func (b BuildResult) GoString() string { return b.String() }

// BuildImage builds locally unless FleetName is set. An engine failure returns a failed result and an error.
func (c *Client) BuildImage(ctx context.Context, dockerfile string, opts *BuildOptions) (*BuildResult, error) {
	var o BuildOptions
	if opts != nil {
		o = *opts
	}
	_, result, err := c.buildWithClient(ctx, dockerfile, o, nil)
	return result, err
}

// CreateFromBuild builds and starts the immutable image on the same computer.
func (c *Client) CreateFromBuild(ctx context.Context, dockerfile string, build *BuildOptions, opts *CreateOptions) (*Sandbox, error) {
	var b BuildOptions
	var o CreateOptions
	if build != nil {
		b = *build
	}
	if opts != nil {
		o = *opts
	}
	if b.Platform == "" {
		b.Platform = o.Platform
	}
	if o.Platform != "" && o.Platform != b.Platform {
		return nil, errors.New("build and sandbox platforms must match")
	}
	o.Platform = b.Platform
	client, result, err := c.buildWithClient(ctx, dockerfile, b, &o)
	if err != nil {
		return nil, err
	}
	// Keep the endpoint resolved before invoking OnLog, even if the callback
	// changed the environment while the engine was building.
	box, err := client.Create(ctx, result.ImageID, &o)
	if err != nil {
		return nil, err
	}
	box.buildLogs = result.Logs
	return box, nil
}

// BuildLogs returns the retained build output for a sandbox created with CreateFromBuild.
func (s *Sandbox) BuildLogs() string { return s.buildLogs }

// ListBuilds returns this client's last 20 completed builds, newest first.
// An empty imageID includes all builds, even failures. The history lives only in memory.
func (c *Client) ListBuilds(imageID string) []BuildResult {
	c.mu.Lock()
	defer c.mu.Unlock()
	out := make([]BuildResult, 0, len(c.builds))
	for i := len(c.builds) - 1; i >= 0; i-- {
		if imageID == "" || c.builds[i].ImageID == imageID {
			out = append(out, c.builds[i])
		}
	}
	return out
}

// ClearBuilds forgets this client's build history. Images and running sandboxes are unchanged.
func (c *Client) ClearBuilds() {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.builds = nil
}

func (c *Client) buildWithClient(ctx context.Context, dockerfile string, o BuildOptions, start *CreateOptions) (*Client, *BuildResult, error) {
	if o.FleetName == "" && runtime.GOOS == "windows" {
		return nil, nil, errors.New("local image builds require macOS or Linux")
	}
	if o.Timeout < 0 || (o.Platform != "" && o.Platform != "linux/arm64" && o.Platform != "linux/amd64") ||
		(o.Network != "" && o.Network != "off" && o.Network != "internet") {
		return nil, nil, errors.New("use a positive build timeout, linux/arm64 or linux/amd64, and network off or internet")
	}
	client, err := c.configured()
	if err != nil {
		return nil, nil, err
	}
	// Reject invalid sandbox options before running any Dockerfile instructions.
	if start != nil {
		if _, err := client.validateCreate(*start); err != nil {
			return nil, nil, err
		}
	}
	engine := client
	if o.FleetName != "" {
		if _, local := client.localSettings(); !client.keyed || local == nil || !validResource(o.FleetName) || strings.HasPrefix(o.FleetName, "vmpal-image-") || o.Network == "internet" {
			return nil, nil, errors.New("use a Fleet client, a unique image name and network off for Fleet builds")
		}
	} else if client.Socket == "" {
		if _, err := client.localSettings(); err != nil {
			return nil, nil, errors.New("build images locally using the VMPal socket or a local Settings client")
		}
		engine, err = c.localClient(os.Getenv("VMPAL_SANDBOX_SOCKET"))
		if err != nil {
			return nil, nil, err
		}
	}
	if o.Timeout == 0 {
		o.Timeout = 10 * time.Minute
	}
	ctx, cancel := context.WithTimeout(ctx, o.Timeout)
	defer cancel()
	if err := ctx.Err(); err != nil {
		return nil, nil, err
	}
	archive, err := buildContext(dockerfile, o.Files)
	if err != nil {
		return nil, nil, err
	}

	result := BuildResult{ID: newUUID(), StartedAt: time.Now(), Status: "failed"}
	var image string
	if o.FleetName != "" {
		image, err = client.runFleetBuild(ctx, archive, o, &result)
	} else {
		image, err = client.runBuild(ctx, engine.Socket, archive, o, &result)
	}
	if ctx.Err() != nil {
		err = ctx.Err()
	}
	result.Duration = time.Since(result.StartedAt)
	if err == nil {
		result.Status, result.ImageID = "ready", image
	}
	c.mu.Lock()
	if len(c.builds) == 20 {
		c.builds = slices.Delete(c.builds, 0, 1)
	}
	c.builds = append(c.builds, result)
	c.mu.Unlock()
	return client, &result, err
}

// Context entries are regular files only. Validate the entire namespace before
// building the archive, including file vs. directory collisions in either order.
func buildContext(dockerfile string, files map[string][]byte) ([]byte, error) {
	if len(dockerfile) > 1<<20 || !utf8.ValidString(dockerfile) || strings.TrimSpace(dockerfile) == "" || strings.ContainsRune(dockerfile, 0) {
		return nil, errors.New("provide a nonempty UTF-8 Dockerfile of at most 1 MiB without NUL")
	}
	if len(files) > 1024 {
		return nil, errors.New("provide at most 1024 build context files")
	}
	size := len(dockerfile)
	for name, data := range files {
		root, _, _ := strings.Cut(name, "/")
		if len(name) > 100 || !fs.ValidPath(name) || name == "." || strings.ContainsAny(name, ":\\") ||
			strings.IndexFunc(name, unicode.IsControl) >= 0 || strings.EqualFold(root, "Dockerfile") {
			return nil, errors.New("use relative UTF-8 build paths of at most 100 bytes without special components or a Dockerfile override")
		}
		for i := range name {
			if name[i] == '/' {
				if _, found := files[name[:i]]; found {
					return nil, errors.New("a build context file cannot also be a directory")
				}
			}
		}
		if len(data) > 16<<20-size {
			return nil, errors.New("build context exceeds 16 MiB")
		}
		size += len(data)
	}

	var buf bytes.Buffer
	buf.Grow(size + 1024*(len(files)+2))
	tw := tar.NewWriter(&buf)
	write := func(name string, data []byte) error {
		h := tar.Header{Typeflag: tar.TypeReg, Mode: 0644, Name: name, Size: int64(len(data)), Format: tar.FormatUSTAR}
		// archive/tar otherwise emits PAX extensions for non-ASCII names.
		// Put the validated UTF-8 bytes directly in USTAR's 100-byte name field.
		if len(name) != utf8.RuneCountInString(name) {
			h.Name = "_"
		}
		if err := tw.WriteHeader(&h); err != nil {
			return err
		}
		if h.Name != name {
			header := buf.Bytes()[buf.Len()-512:]
			copy(header[:100], name)
			copy(header[148:156], "        ")
			sum := 0
			for _, v := range header {
				sum += int(v)
			}
			copy(header[148:156], fmt.Sprintf("%06o\x00 ", sum))
		}
		_, err := tw.Write(data)
		return err
	}
	if err := write("Dockerfile", []byte(dockerfile)); err != nil {
		return nil, err
	}
	for _, path := range slices.Sorted(maps.Keys(files)) {
		if err := write(path, files[path]); err != nil {
			return nil, err
		}
	}
	if err := tw.Close(); err != nil {
		return nil, err
	}
	return buf.Bytes(), nil
}

func (c *Client) runBuild(ctx context.Context, socket string, archive []byte, o BuildOptions, result *BuildResult) (string, error) {
	// Only send the context over the connection that answered /version.
	// Reconnection could send private files to a replacement socket.
	var dialed atomic.Bool
	deadline, _ := ctx.Deadline()
	unix := http.Transport{DisableCompression: true, DialContext: func(dialContext context.Context, _, _ string) (net.Conn, error) {
		if dialed.Swap(true) {
			return nil, errors.New("verified VMPal connection was closed")
		}
		return (&net.Dialer{Deadline: deadline}).DialContext(dialContext, "unix", socket)
	}}
	defer unix.CloseIdleConnections()
	probe, _ := http.NewRequestWithContext(ctx, "GET", "http://localhost/version", nil)
	res, err := unix.RoundTrip(probe)
	if err != nil {
		return "", ErrNotRunning
	}
	data, err := io.ReadAll(io.LimitReader(res.Body, 65537))
	res.Body.Close()
	var version map[string]any
	if res.StatusCode != 200 || res.Close || err != nil || len(data) > 65536 || json.Unmarshal(data, &version) != nil || version["GitCommit"] != "vmpal" {
		return "", errors.New("the selected socket did not confirm a persistent VMPal engine connection")
	}
	q := url.Values{"networkmode": {"none"}}
	if o.Network == "internet" {
		q.Set("networkmode", "default")
	}
	if o.Platform != "" {
		q.Set("platform", o.Platform)
	}
	req, _ := http.NewRequestWithContext(ctx, "POST", "http://localhost/build?"+q.Encode(), bytes.NewReader(archive))
	req.Close = true
	req.Header.Set("Content-Type", "application/x-tar")
	res, err = unix.RoundTrip(req)
	if err != nil {
		return "", fmt.Errorf("VMPal image build: %w", err)
	}
	defer res.Body.Close()
	if res.StatusCode != 200 {
		return "", &SandboxError{Status: res.StatusCode, Message: fmt.Sprintf("VMPal image build failed (HTTP %d)", res.StatusCode)}
	}
	return c.readBuild(res.Body, o.OnLog, result)
}

var fleetBuildID = regexp.MustCompile("^vmpal-image-[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")

func (c *Client) runFleetBuild(ctx context.Context, archive []byte, o BuildOptions, result *BuildResult) (string, error) {
	q := url.Values{"name": {o.FleetName}}
	if o.Platform != "" {
		q.Set("platform", o.Platform)
	}
	res, err := c.openResponse(ctx, "POST", "/images/build", q, nil, bytes.NewReader(archive))
	if err != nil {
		return "", err
	}
	defer res.Body.Close()
	var reply struct{ ID, Status, Logs string }
	if json.NewDecoder(io.LimitReader(res.Body, 1<<20)).Decode(&reply) != nil || reply.Status != "ready" || !fleetBuildID.MatchString(reply.ID) || len(reply.Logs) > 64<<10 {
		return "", errors.New("invalid Fleet build response")
	}
	result.Logs = strings.ReplaceAll(reply.Logs, c.Key, "[key]")
	if o.OnLog != nil && result.Logs != "" {
		o.OnLog(result.Logs)
	}
	return reply.ID, nil
}

var builtImageID = regexp.MustCompile("^sha256:[a-f0-9]{64}$")

func (c *Client) readBuild(r io.Reader, onLog func(string), result *BuildResult) (string, error) {
	const limit = 64 << 10
	var tail []byte
	redact := func(text string) string {
		if c.Key != "" {
			text = strings.ReplaceAll(text, c.Key, "[key]")
		}
		return text
	}
	trim := func(data []byte) []byte {
		if len(data) > limit {
			result.Truncated = true
			data = data[len(data)-limit:]
			for !utf8.RuneStart(data[0]) {
				data = data[1:]
			}
		}
		return data
	}
	// Recheck the complete tail in case a key spanned two stream events.
	defer func() { result.Logs = string(trim([]byte(redact(string(tail))))) }()
	log := func(chunk string) {
		if chunk == "" {
			return
		}
		tail = trim(append(tail, chunk...))
		if onLog != nil {
			onLog(redact(chunk))
		}
	}
	var id string
	scan := bufio.NewScanner(r)
	scan.Buffer(nil, 1<<20)
	for scan.Scan() {
		line := bytes.TrimSpace(scan.Bytes())
		if len(line) == 0 {
			continue
		}
		var event map[string]any
		if !utf8.Valid(line) || json.Unmarshal(line, &event) != nil || event == nil {
			return "", errors.New("invalid VMPal build response")
		}
		if raw, ok := event["stream"]; ok {
			text, ok := raw.(string)
			if !ok {
				return "", errors.New("invalid VMPal build log")
			}
			log(text)
		}
		detail, hasDetail := event["errorDetail"]
		plain, hasError := event["error"]
		if hasDetail || hasError {
			fields, _ := detail.(map[string]any)
			msg, _ := fields["message"].(string)
			if msg == "" {
				msg, _ = plain.(string)
			}
			log(msg)
			return "", errors.New("VMPal image build failed (see build logs)")
		}
		if aux, ok := event["aux"]; ok {
			fields, _ := aux.(map[string]any)
			next, _ := fields["ID"].(string)
			if !builtImageID.MatchString(next) || id != "" && id != next {
				return "", errors.New("invalid VMPal build image ID")
			}
			id = next
		}
	}
	if err := scan.Err(); err != nil {
		return "", fmt.Errorf("reading VMPal build output: %w", err)
	}
	if id == "" {
		return "", errors.New("VMPal build returned no image ID")
	}
	return id, nil
}
