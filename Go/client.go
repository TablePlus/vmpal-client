// Package vmpal runs commands in disposable Linux VMs using the native VMPal
// sandbox API on macOS and Linux. The zero value of Client discovers VMPal.
package vmpal

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

// Client is safe for concurrent use. Set URL (including /v1) and Key together
// to use an explicit endpoint, or set Socket to override local discovery.
// Do not change these fields or copy the client after the first request.
type Client struct {
	URL, Key, Socket string
	mu               sync.Mutex
	found            *endpoint
}

type endpoint struct {
	URL string
	Key string
	API int
}

// SandboxError describes a refusal from the engine. Status is zero for a local failure.
type SandboxError struct {
	Status  int
	Message string
}

func (e *SandboxError) Error() string { return e.Message }

// ErrNotRunning indicates that the local container engine could not be reached.
var ErrNotRunning = errors.New("VMPal is not running. Turn on Containers in Settings or run vmpal containers on.")

// Use direct connections. A sandbox key must never follow a redirect.
var transport = &http.Transport{
	DialContext:           (&net.Dialer{Timeout: 30 * time.Second, KeepAlive: 30 * time.Second}).DialContext,
	ResponseHeaderTimeout: 85 * time.Second,
	TLSHandshakeTimeout:   15 * time.Second,
	DisableKeepAlives:     true,
	DisableCompression:    true,
}

func refusal(res *http.Response) error {
	defer res.Body.Close()
	var reply struct{ Message string }
	if json.NewDecoder(io.LimitReader(res.Body, 1<<20)).Decode(&reply) != nil || reply.Message == "" {
		reply.Message = fmt.Sprintf("VMPal answered %d.", res.StatusCode)
	}
	return &SandboxError{Status: res.StatusCode, Message: reply.Message}
}

func discover(ctx context.Context, socket string) (*endpoint, error) {
	if socket == "" {
		home, err := os.UserHomeDir()
		if err != nil {
			return nil, err
		}
		socket = filepath.Join(home, ".vmpal", "docker.sock")
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	unix := http.Transport{DisableKeepAlives: true, DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, "unix", socket)
	}}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, "http://localhost/_vmpal/sandbox-api", nil)
	if err != nil {
		return nil, err
	}
	res, err := unix.RoundTrip(req)
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, ErrNotRunning
	}
	if res.StatusCode == http.StatusNotFound {
		res.Body.Close()
		return nil, &SandboxError{Status: 404, Message: "This VMPal has no sandbox API yet. Please update VMPal."}
	}
	if res.StatusCode != http.StatusOK {
		return nil, refusal(res)
	}
	defer res.Body.Close()
	var ep endpoint
	if err = json.NewDecoder(io.LimitReader(res.Body, 65536)).Decode(&ep); err != nil {
		return nil, fmt.Errorf("VMPal discovery: %w", err)
	}
	u, err := url.Parse(ep.URL)
	if err != nil || u.Scheme != "http" || !net.ParseIP(u.Hostname()).IsLoopback() || u.User != nil || u.Path != "/v1" || u.RawQuery != "" || u.Fragment != "" || ep.Key == "" || ep.API != 1 {
		return nil, errors.New("VMPal returned an invalid local sandbox endpoint")
	}
	return &ep, nil
}

func (c *Client) address(ctx context.Context, stale *endpoint) (*endpoint, error) {
	if stale == nil && (c.URL != "" || c.Key != "" || c.Socket == "") {
		address, key := c.URL, c.Key
		if address == "" && key == "" {
			address, key = os.Getenv("VMPAL_SANDBOX_URL"), os.Getenv("VMPAL_SANDBOX_KEY")
		}
		if address != "" || key != "" {
			if address == "" || key == "" {
				return nil, errors.New("set VMPAL_SANDBOX_URL and VMPAL_SANDBOX_KEY together")
			}
			u, err := url.Parse(address)
			if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Hostname() == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" {
				return nil, errors.New("invalid VMPAL_SANDBOX_URL")
			}
			return &endpoint{URL: strings.TrimRight(address, "/"), Key: key}, nil
		}
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.found == nil || c.found == stale {
		socket := c.Socket
		if socket == "" {
			socket = os.Getenv("VMPAL_SANDBOX_SOCKET")
		}
		ep, err := discover(ctx, socket)
		if err != nil {
			return nil, err
		}
		c.found = ep
	}
	return c.found, nil
}

// Do not replay a streamed upload. Retrying a JSON create is safe only when
// the server refused authentication or the connection never opened.
func (c *Client) open(ctx context.Context, method, path string, q url.Values, payload []byte, stream io.Reader) (io.ReadCloser, error) {
	ep, err := c.address(ctx, nil)
	if err != nil {
		return nil, err
	}
	if len(q) > 0 {
		path += "?" + q.Encode()
	}
	for attempt := 0; ; attempt++ {
		body := stream
		if payload != nil {
			body = bytes.NewReader(payload)
		}
		req, err := http.NewRequestWithContext(ctx, method, ep.URL+path, body)
		if err != nil {
			return nil, err
		}
		req.Header.Set("Authorization", "Bearer "+ep.Key)
		if payload != nil {
			req.Header.Set("Content-Type", "application/json")
		}
		if stream != nil {
			req.Header.Set("Content-Type", "application/octet-stream")
			if strings.HasSuffix(req.URL.Path, "/archive") {
				req.Header.Set("Content-Type", "application/x-tar")
			}
		}
		res, err := transport.RoundTrip(req)
		var op *net.OpError
		refused := errors.As(err, &op) && op.Op == "dial"
		if attempt == 0 && stream == nil && ep.API == 1 && (refused || (res != nil && res.StatusCode == 401)) {
			fresh, lookupErr := c.address(ctx, ep)
			if lookupErr != nil || *fresh != *ep {
				if res != nil {
					res.Body.Close()
				}
				if lookupErr != nil {
					return nil, lookupErr
				}
				ep = fresh
				continue
			}
		}
		if err != nil {
			return nil, err
		}
		if res.StatusCode < 200 || res.StatusCode >= 300 {
			return nil, refusal(res)
		}
		return res.Body, nil
	}
}

func (c *Client) call(ctx context.Context, method, path string, q url.Values, body, out any, retry bool) error {
	var payload []byte
	if body != nil {
		b, err := json.Marshal(body)
		if err != nil {
			return err
		}
		payload = b
	}
	for {
		callCtx, cancel := context.WithTimeout(ctx, 85*time.Second)
		r, err := c.open(callCtx, method, path, q, payload, nil)
		if err == nil {
			var data []byte
			data, err = io.ReadAll(r)
			r.Close()
			if err == nil {
				cancel()
				if out == nil {
					return nil
				}
				return json.Unmarshal(data, out)
			}
		}
		cancel()
		if ctx.Err() != nil {
			return ctx.Err()
		}
		var netErr net.Error
		if !retry || !(errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) || errors.As(err, &netErr)) {
			return err
		}
		retry = false
	}
}
