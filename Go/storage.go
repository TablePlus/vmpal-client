package vmpal

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"regexp"
	"strings"
)

// Image is a captured disk on a local Mac or Linux host. Pass its ID to Create.
type Image struct {
	ID        string `json:"id"`
	Name      string `json:"name"`
	Status    string `json:"status"`
	DiskMiB   int    `json:"disk_mib"`
	CreatedAt string `json:"created_at"`
	UpdatedAt string `json:"updated_at"`
}

// Volume is a named disk independent of the lifetime of its sandbox.
type Volume struct {
	ID        string `json:"id"`
	Name      string `json:"name"`
	Status    string `json:"status"`
	Type      string `json:"type"`
	SizeGiB   int    `json:"size_gib"`
	CreatedAt string `json:"created_at"`
	UpdatedAt string `json:"updated_at"`
}

// VolumeMount attaches a local disk by ID or name. Only one writable mount
// at /mnt/<name> is supported, and it can belong to only one sandbox.
type VolumeMount struct {
	Volume    string `json:"volume"`
	MountPath string `json:"mount_path"`
}

var storageName = regexp.MustCompile(`^[A-Za-z0-9_.-]{1,64}$`)
var mountPath = regexp.MustCompile(`^/mnt/[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`)

func validResource(id string) bool {
	return storageName.MatchString(id) && id != "." && id != ".." && id != "search"
}

func validateMounts(mounts []VolumeMount) error {
	if len(mounts) > 1 {
		return errors.New("a sandbox can mount one volume")
	}
	for _, m := range mounts {
		if !validResource(m.Volume) || !mountPath.MatchString(m.MountPath) || m.MountPath == "/mnt/scratch" {
			return errors.New("specify a volume ID or name and MountPath /mnt/<name> other than /mnt/scratch")
		}
	}
	return nil
}

func (c *Client) storageClient() (*Client, error) {
	client, err := c.configured()
	if err != nil {
		return nil, err
	}
	if !client.keyed {
		return nil, errors.New("named volumes and disk images require a local Settings client key on macOS or Linux")
	}
	return client, nil
}

// CaptureImage saves a persistent disk locally. Use the returned ID to create
// independent sandboxes. The server rejects mounts and network policies.
func (s *Sandbox) CaptureImage(ctx context.Context, name string) (*Image, error) {
	if err := s.checkLifecycle(); err != nil {
		return nil, err
	}
	if !validResource(name) || strings.HasPrefix(name, "vmpal-image-") {
		return nil, errors.New("invalid image name")
	}
	var result struct{ ID string }
	if err := s.call(ctx, "POST", "/images", nil, map[string]string{"name": name}, &result, false); err != nil {
		return nil, err
	}
	var image Image
	if err := s.client.storageItem(ctx, "GET", "images", result.ID, &image); err != nil {
		return nil, fmt.Errorf("captured image %q, but could not read it: %w", result.ID, err)
	}
	return &image, nil
}

// CreateVolume creates one writable disk. Its optional size is 1 to 512 GiB.
func (c *Client) CreateVolume(ctx context.Context, name string, sizeGiB ...int) (*Volume, error) {
	if !validResource(name) || strings.HasPrefix(name, "vol_") {
		return nil, errors.New("invalid disk volume name")
	}
	if len(sizeGiB) > 1 || len(sizeGiB) == 1 && (sizeGiB[0] < 1 || sizeGiB[0] > 512) {
		return nil, errors.New("volume size must be 1 to 512 GiB")
	}
	client, err := c.storageClient()
	if err != nil {
		return nil, err
	}
	body := map[string]any{"name": name}
	if len(sizeGiB) == 1 {
		body["size_gib"] = sizeGiB[0]
	}
	var volume Volume
	if err = client.call(ctx, "POST", "/volumes", nil, body, &volume, false); err != nil {
		return nil, err
	}
	if !validResource(volume.ID) {
		return nil, errors.New("invalid volume ID returned by VMPal")
	}
	return &volume, nil
}

func (c *Client) storageItem(ctx context.Context, method, kind, id string, out any) error {
	if !validResource(id) {
		return errors.New("invalid image or volume ID or name")
	}
	// A deleted name may already have been reused. Never replay a deletion.
	return c.call(ctx, method, "/"+kind+"/"+id, nil, nil, out, method == "GET")
}

// GetImage looks up a saved image by ID or name.
func (c *Client) GetImage(ctx context.Context, id string) (*Image, error) {
	client, err := c.storageClient()
	if err != nil {
		return nil, err
	}
	var image Image
	if err = client.storageItem(ctx, "GET", "images", id, &image); err != nil {
		return nil, err
	}
	return &image, nil
}

// GetVolume looks up a disk volume by ID or name.
func (c *Client) GetVolume(ctx context.Context, id string) (*Volume, error) {
	client, err := c.storageClient()
	if err != nil {
		return nil, err
	}
	var volume Volume
	if err = client.storageItem(ctx, "GET", "volumes", id, &volume); err != nil {
		return nil, err
	}
	return &volume, nil
}

// DeleteImage permanently deletes a saved image by ID or name.
func (c *Client) DeleteImage(ctx context.Context, id string) error {
	client, err := c.storageClient()
	if err != nil {
		return err
	}
	return client.storageItem(ctx, "DELETE", "images", id, nil)
}

// DeleteVolume permanently deletes an unattached disk by ID or name.
func (c *Client) DeleteVolume(ctx context.Context, id string) error {
	client, err := c.storageClient()
	if err != nil {
		return err
	}
	return client.storageItem(ctx, "DELETE", "volumes", id, nil)
}

// ListImages returns all saved images available to the current client.
func (c *Client) ListImages(ctx context.Context) ([]Image, error) {
	return listStorage[Image](ctx, c, "images")
}

// ListVolumes returns all disk volumes available to the current client.
func (c *Client) ListVolumes(ctx context.Context) ([]Volume, error) {
	return listStorage[Volume](ctx, c, "volumes")
}

func listStorage[T Image | Volume](ctx context.Context, c *Client, kind string) ([]T, error) {
	client, err := c.storageClient()
	if err != nil {
		return nil, err
	}
	result := []T{}
	seen := map[string]bool{}
	q := url.Values{}
	for {
		var page map[string]json.RawMessage
		if err = client.call(ctx, "GET", "/"+kind, q, nil, &page, true); err != nil {
			return nil, err
		}
		var items []T
		if err = json.Unmarshal(page[kind], &items); err != nil {
			return nil, err
		}
		result = append(result, items...)
		var cursor string
		if data := page["next_cursor"]; data != nil {
			if err = json.Unmarshal(data, &cursor); err != nil {
				return nil, err
			}
		}
		if cursor == "" {
			return result, nil
		}
		if seen[cursor] {
			return nil, fmt.Errorf("VMPal returned a repeated %s list cursor", kind)
		}
		seen[cursor] = true
		q.Set("cursor", cursor)
	}
}
