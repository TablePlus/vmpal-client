package vmpal

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"iter"
	"maps"
	"net/url"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

// WaitOptions defines a state and a time limit. Until defaults to ready.
// Wait waits up to ten minutes by default. BatchWait takes a single snapshot
// after up to 25 seconds by default (maximum 60 seconds).
type WaitOptions struct {
	Until   string
	Timeout time.Duration
}

var sandboxStatuses = []string{"queued", "pending", "assigned", "booting", "running", "pausing", "paused", "stopping", "stopped", "deleting", "deleted", "failed", "lost"}

func waitTarget(opts *WaitOptions, fallback time.Duration) (string, time.Duration, error) {
	var o WaitOptions
	if opts != nil {
		o = *opts
	}
	if o.Timeout < 0 {
		return "", 0, errors.New("timeout must be positive")
	}
	if o.Timeout == 0 {
		o.Timeout = fallback
	}
	if o.Until == "" || o.Until == "ready" {
		o.Until = "running"
	}
	if !slices.Contains(sandboxStatuses, o.Until) {
		return "", 0, errors.New("unknown sandbox status")
	}
	return o.Until, o.Timeout, nil
}

func waitQuery(target string, timeout time.Duration) url.Values {
	return url.Values{"wait": {target}, "timeout_ms": {strconv.FormatInt(max(1, timeout.Milliseconds()), 10)}}
}

// Wait waits for the requested state without taking ownership of cleanup.
// With a native connection, only readiness is supported.
func (s *Sandbox) Wait(ctx context.Context, opts *WaitOptions) (*Info, error) {
	target, timeout, err := waitTarget(opts, 10*time.Minute)
	if err != nil {
		return nil, err
	}
	if !s.client.keyed && target != "running" {
		return nil, errors.New("waiting for other states requires a Settings or Fleet client key")
	}
	path, err := sandboxPath(s.ID)
	if err != nil {
		return nil, err
	}
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	deadline, _ := ctx.Deadline()
	for {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		q := waitQuery(target, min(25*time.Second, time.Until(deadline)))
		if !s.client.keyed {
			q = url.Values{"wait": {strconv.Itoa(waitSeconds)}}
		}
		info, err := s.client.fetchInfo(ctx, "GET", path, q, nil, true)
		if err != nil {
			return nil, err
		}
		if info.ID != s.ID {
			return nil, errors.New("VMPal returned a different sandbox ID")
		}
		if info.Status == target || info.Status == "" && (info.State == target || target == "running" && info.State == "ready") {
			return info, nil
		}
		if info.State == "failed" || info.State == "deleted" && info.Status != "deleting" || !s.client.keyed && info.State != "creating" {
			if info.Error != "" {
				return nil, &SandboxError{Message: info.Error}
			}
			return nil, fmt.Errorf("sandbox is %s", info.State)
		}
	}
}

// SearchOptions filters one server-side page. Use the same filters and
// NextCursor to fetch the next page. Classes are linux and vm.
type SearchOptions struct {
	Q, Name         string
	Status, Classes []string
	Labels          map[string]string
	Persistent      *bool
	Sort, Order     string
	Limit           int
	Cursor          string
}

type SearchPage struct {
	Sandboxes     []Info
	NextCursor    string
	Total         int
	TotalRelation string
}

func (c *Client) queryClient() (*Client, error) {
	client, err := c.configured()
	if err != nil {
		return nil, err
	}
	if !client.keyed {
		return nil, errors.New("sandbox queries require a Settings or Fleet client key")
	}
	return client, nil
}

func (client *Client) querySandboxes(ctx context.Context, path string, q url.Values) (*SearchPage, error) {
	var data struct {
		Sandboxes     []json.RawMessage
		NextCursor    string `json:"next_cursor"`
		Total         int
		TotalRelation string `json:"total_relation"`
	}
	if err := client.call(ctx, "GET", path, q, nil, &data, true); err != nil {
		return nil, err
	}
	page := &SearchPage{Sandboxes: make([]Info, 0, len(data.Sandboxes)), NextCursor: data.NextCursor, Total: data.Total, TotalRelation: data.TotalRelation}
	seen := make(map[string]bool)
	for _, item := range data.Sandboxes {
		info, err := decodeInfo(item)
		if err != nil {
			return nil, err
		}
		if !apiID.MatchString(info.ID) || seen[info.ID] || info.State == "" {
			return nil, errors.New("invalid or repeated sandbox in response")
		}
		seen[info.ID] = true
		page.Sandboxes = append(page.Sandboxes, info)
	}
	return page, nil
}

// Search filters sandboxes on a Settings or Fleet endpoint.
func (c *Client) Search(ctx context.Context, opts *SearchOptions) (*SearchPage, error) {
	query, err := searchQuery(opts)
	if err != nil {
		return nil, err
	}
	client, err := c.queryClient()
	if err != nil {
		return nil, err
	}
	return client.querySandboxes(ctx, "/sandboxes/search", query)
}

func searchQuery(opts *SearchOptions) (url.Values, error) {
	var o SearchOptions
	if opts != nil {
		o = *opts
	}
	if o.Limit < 0 || o.Limit > 200 {
		return nil, errors.New("limit must be from 1 to 200")
	}
	if !slices.Contains([]string{"", "asc", "desc"}, o.Order) {
		return nil, errors.New("order must be asc or desc")
	}
	if !slices.Contains([]string{"", "created_at", "updated_at", "last_activity_at", "name", "cores", "memory_mib", "disk_mib"}, o.Sort) {
		return nil, errors.New("invalid sandbox sort field")
	}
	var statuses []string
	for _, status := range o.Status {
		switch status {
		case "creating":
			statuses = append(statuses, "queued", "pending", "assigned", "booting")
		case "ready":
			statuses = append(statuses, "running")
		default:
			if !slices.Contains(sandboxStatuses, status) {
				return nil, errors.New("unknown sandbox status")
			}
			statuses = append(statuses, status)
		}
	}
	for _, class := range o.Classes {
		if class != "linux" && class != "vm" {
			return nil, errors.New("class must be linux or vm")
		}
	}
	query := url.Values{}
	for name, value := range map[string]string{"q": o.Q, "name": o.Name, "status": strings.Join(statuses, ","), "class": strings.Join(o.Classes, ","), "sort": o.Sort, "order": o.Order, "cursor": o.Cursor} {
		if value != "" {
			query.Set(name, value)
		}
	}
	if o.Limit != 0 {
		query.Set("limit", strconv.Itoa(o.Limit))
	}
	if o.Persistent != nil {
		query.Set("persistent", strconv.FormatBool(*o.Persistent))
	}
	if o.Labels != nil {
		labels, err := json.Marshal(o.Labels)
		if err != nil {
			return nil, err
		}
		query.Set("labels", string(labels))
	}
	return query, nil
}

// SearchAll reads pages on demand using the client and filters at call time.
// Limit sets the page size. Break to stop without requesting the next page.
func (c *Client) SearchAll(ctx context.Context, opts *SearchOptions) iter.Seq2[Info, error] {
	filters, err := searchQuery(opts)
	var client *Client
	if err == nil {
		client, err = c.queryClient()
	}
	return func(yield func(Info, error) bool) {
		if err != nil {
			yield(Info{}, err)
			return
		}
		query := maps.Clone(filters)
		seen := map[string]bool{query.Get("cursor"): true}
		for {
			if err := ctx.Err(); err != nil {
				yield(Info{}, err)
				return
			}
			page, err := client.querySandboxes(ctx, "/sandboxes/search", query)
			if err != nil {
				yield(Info{}, err)
				return
			}
			if page.NextCursor != "" && seen[page.NextCursor] {
				yield(Info{}, errors.New("repeated search cursor"))
				return
			}
			for _, item := range page.Sandboxes {
				if err := ctx.Err(); err != nil {
					yield(Info{}, err)
					return
				}
				if !yield(item, nil) {
					return
				}
			}
			if page.NextCursor == "" {
				return
			}
			seen[page.NextCursor] = true
			query.Set("cursor", page.NextCursor)
		}
	}
}

// FindByName returns all exact, case-sensitive matches except deleting and
// deleted sandboxes. Names may repeat, so select a sandbox by ID before use.
func (c *Client) FindByName(ctx context.Context, name string) ([]Info, error) {
	if !utf8.ValidString(name) || strings.TrimSpace(name) == "" {
		return nil, errors.New("specify a non-blank UTF-8 sandbox name")
	}
	matches := []Info{}
	for item, err := range c.SearchAll(ctx, &SearchOptions{Name: name}) {
		if err != nil {
			return nil, err
		}
		state := item.Status
		if state == "" {
			state = item.State
		}
		if item.Name == name && state != "deleted" && state != "deleting" {
			matches = append(matches, item)
		}
	}
	return matches, nil
}

// BatchWait returns all visible records in input order as soon as one matches,
// ends or goes missing, or the poll expires. Missing IDs are omitted.
func (c *Client) BatchWait(ctx context.Context, ids []string, opts *WaitOptions) ([]Info, error) {
	target, timeout, err := waitTarget(opts, 25*time.Second)
	if err != nil {
		return nil, err
	}
	if timeout > 60*time.Second {
		return nil, errors.New("batch wait timeout cannot exceed 60 seconds")
	}
	if len(ids) < 1 || len(ids) > 200 {
		return nil, errors.New("provide 1 to 200 sandbox IDs")
	}
	index := make(map[string]int, len(ids))
	for i, id := range ids {
		if _, seen := index[id]; seen || !apiID.MatchString(id) {
			return nil, errors.New("invalid or repeated sandbox ID")
		}
		index[id] = i
	}
	q := waitQuery(target, timeout)
	q.Set("ids", strings.Join(ids, ","))
	client, err := c.queryClient()
	if err != nil {
		return nil, err
	}
	page, err := client.querySandboxes(ctx, "/sandboxes/batch-wait", q)
	if err != nil {
		return nil, err
	}
	for _, info := range page.Sandboxes {
		if _, ok := index[info.ID]; !ok {
			return nil, errors.New("VMPal returned an unexpected sandbox ID")
		}
	}
	slices.SortFunc(page.Sandboxes, func(a, b Info) int { return index[a.ID] - index[b.ID] })
	return page.Sandboxes, nil
}
