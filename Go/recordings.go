package vmpal

import (
	"context"
	"errors"
	"io"
	"mime"
	"regexp"
	"time"
)

// RecordingOptions controls capture. Zero FPS and MaxSeconds use the host
// defaults of 5 frames per second and 600 seconds. Cursor defaults to true.
type RecordingOptions struct {
	FPS        int   `json:"fps,omitempty"`
	MaxSeconds int   `json:"maxSeconds,omitempty"`
	Cursor     *bool `json:"cursor,omitempty"`
}

// Recording describes one video on the clone. Download it before deleting the sandbox.
type Recording struct {
	ID         string    `json:"id"`
	State      string    `json:"state"` // recording, ready or failed
	StartedAt  time.Time `json:"startedAt"`
	DurationMS int64     `json:"durationMs"`
	Bytes      int64     `json:"bytes"`
	FPS        int       `json:"fps"`
	Error      string    `json:"error,omitempty"`
}

// Recordings is bound to a single VM clone.
type Recordings struct{ computer Computer }

var recordingID = regexp.MustCompile(`^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$`)
var errRecording = errors.New("invalid screen recording response")

const maxRecordingBytes = 32 << 20

func (r Recording) valid() bool {
	return recordingID.MatchString(r.ID) && !r.StartedAt.IsZero() &&
		(r.State == "recording" || r.State == "ready" || r.State == "failed") &&
		r.DurationMS >= 0 && r.Bytes >= 0 && r.Bytes <= maxRecordingBytes && r.FPS >= 1 && r.FPS <= 12
}

func (r *Recordings) call(ctx context.Context, method, suffix string, body, out any) error {
	if err := r.computer.available(); err != nil {
		return err
	}
	if r.computer.box.toolbox != "" {
		return errors.New("recording requires a VM clone")
	}
	return r.computer.box.call(ctx, method, "/recordings"+suffix, nil, body, out, false)
}

// Start begins recording. A clone can have one active recording at a time.
func (r *Recordings) Start(ctx context.Context, opts *RecordingOptions) (*Recording, error) {
	if opts == nil {
		opts = &RecordingOptions{}
	}
	if opts.FPS < 0 || opts.FPS > 12 || opts.MaxSeconds < 0 || opts.MaxSeconds > 600 {
		return nil, errors.New("use 1 to 12 FPS and 1 to 600 seconds, or zero for defaults")
	}
	var item Recording
	if err := r.call(ctx, "POST", "/start", opts, &item); err != nil {
		return nil, err
	}
	if !item.valid() {
		return nil, errRecording
	}
	return &item, nil
}

// List returns all recordings stored on this clone.
func (r *Recordings) List(ctx context.Context) ([]Recording, error) {
	var reply struct {
		Recordings []Recording `json:"recordings"`
	}
	if err := r.call(ctx, "GET", "", nil, &reply); err != nil {
		return nil, err
	}
	if reply.Recordings == nil {
		return nil, errRecording
	}
	seen := make(map[string]bool)
	for _, item := range reply.Recordings {
		if !item.valid() || seen[item.ID] {
			return nil, errRecording
		}
		seen[item.ID] = true
	}
	return reply.Recordings, nil
}

func (r *Recordings) metadata(ctx context.Context, id, method, suffix string, body any) (*Recording, error) {
	if !recordingID.MatchString(id) {
		return nil, errors.New("invalid recording ID")
	}
	var item Recording
	if err := r.call(ctx, method, "/"+id+suffix, body, &item); err != nil {
		return nil, err
	}
	if !item.valid() || item.ID != id {
		return nil, errRecording
	}
	return &item, nil
}

// Get fetches the latest state, duration and size of a recording.
func (r *Recordings) Get(ctx context.Context, id string) (*Recording, error) {
	return r.metadata(ctx, id, "GET", "", nil)
}

// Stop finalizes a recording, or returns its final state if it has stopped.
func (r *Recordings) Stop(ctx context.Context, id string) (*Recording, error) {
	return r.metadata(ctx, id, "POST", "/stop", struct{}{})
}

// Download returns up to 32 MiB of MP4 video for a ready recording.
func (r *Recordings) Download(ctx context.Context, id string) ([]byte, error) {
	if err := r.computer.available(); err != nil {
		return nil, err
	}
	if !recordingID.MatchString(id) {
		return nil, errors.New("invalid recording ID")
	}
	box := r.computer.box
	base, err := sandboxPath(box.ID)
	if err != nil {
		return nil, err
	}
	ctx, cancel := context.WithTimeout(ctx, 85*time.Second)
	defer cancel()
	res, err := box.client.openResponse(ctx, "GET", base+"/recordings/"+id+"/download", nil, nil, nil)
	if err != nil {
		return nil, err
	}
	defer res.Body.Close()
	typ, _, err := mime.ParseMediaType(res.Header.Get("Content-Type"))
	if err != nil || typ != "video/mp4" {
		return nil, errRecording
	}
	if res.ContentLength > maxRecordingBytes {
		return nil, errors.New("recording exceeds 32 MiB")
	}
	data, err := io.ReadAll(io.LimitReader(res.Body, maxRecordingBytes+1))
	if err != nil {
		return nil, err
	}
	if len(data) > maxRecordingBytes {
		return nil, errors.New("recording exceeds 32 MiB")
	}
	if len(data) < 12 || string(data[4:8]) != "ftyp" {
		return nil, errRecording
	}
	return data, nil
}

// Delete removes a finished recording from the clone.
func (r *Recordings) Delete(ctx context.Context, id string) error {
	if !recordingID.MatchString(id) {
		return errors.New("invalid recording ID")
	}
	var reply struct {
		OK bool `json:"ok"`
	}
	if err := r.call(ctx, "DELETE", "/"+id, nil, &reply); err != nil {
		return err
	}
	if !reply.OK {
		return errRecording
	}
	return nil
}
