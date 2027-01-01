package vmpal

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"io"
	"mime"
	"slices"
	"strconv"
	"strings"
)

// FileEvent names a path relative to the watched directory. An overflow
// event indicates missed changes. Refresh the directory listing in that case.
type FileEvent struct {
	Type      string `json:"type"`
	Name      string `json:"name"`
	IsDir     bool   `json:"isDir"`
	Timestamp int64  `json:"timestamp"` // Unix milliseconds
	Dropped   bool   `json:"dropped"`
}

// FileWatch delivers filesystem events until stopped, cancelled or disconnected.
type FileWatch struct {
	cancel context.CancelCauseFunc
	done   chan struct{}
	err    error
}

var stopFileWatch = errors.New("stopped file watch")

// Stop requests shutdown. It can also be called from the callback.
func (w *FileWatch) Stop() error { w.cancel(stopFileWatch); return nil }

// Wait joins the watcher after the final callback returns.
func (w *FileWatch) Wait() error { <-w.done; return w.err }

// Watch opens a server-sent event stream on a Linux directory. Callbacks run
// in order, one at a time. Call Stop or cancel ctx to close the stream.
func (s *Sandbox) Watch(ctx context.Context, folder string, recursive bool, onEvent func(FileEvent)) (*FileWatch, error) {
	if err := s.checkFileAPI(); err != nil {
		return nil, err
	}
	if onEvent == nil {
		return nil, errors.New("watch needs a callback")
	}
	q, err := filePathQuery(folder)
	if err != nil {
		return nil, err
	}
	q.Set("recursive", strconv.FormatBool(recursive))
	ctx, cancel := context.WithCancelCause(ctx)
	response, err := s.client.openResponse(ctx, "GET", s.toolbox+"/files/watch", q, nil, nil)
	if err != nil {
		cancel(err)
		return nil, err
	}
	kind, _, err := mime.ParseMediaType(response.Header.Get("Content-Type"))
	if err != nil || kind != "text/event-stream" {
		response.Body.Close()
		cancel(nil)
		return nil, errors.New("expected a file event stream")
	}
	w := &FileWatch{cancel: cancel, done: make(chan struct{})}
	go func() {
		defer close(w.done)
		defer cancel(nil)
		defer response.Body.Close()
		w.err = readFileEvents(ctx, response.Body, onEvent)
		if reason := context.Cause(ctx); reason == stopFileWatch {
			w.err = nil
		} else if reason != nil {
			w.err = reason
		}
	}()
	return w, nil
}

func readFileEvents(ctx context.Context, reader io.Reader, emit func(FileEvent)) error {
	scanner := bufio.NewScanner(reader)
	kind := ""
	var data strings.Builder
	for scanner.Scan() {
		if err := ctx.Err(); err != nil {
			return err
		}
		line := scanner.Text()
		if line != "" {
			key, value, _ := strings.Cut(line, ":")
			value = strings.TrimPrefix(value, " ")
			switch key {
			case "event":
				kind = value
			case "data":
				if data.Len()+len(value) >= 65536 {
					return errors.New("file event exceeds 64 KiB")
				}
				data.WriteString(value)
				data.WriteByte('\n')
			}
			continue
		}
		switch kind {
		case "fs":
			var event FileEvent
			if err := json.Unmarshal([]byte(data.String()), &event); err != nil || event.Name == "" ||
				!slices.Contains([]string{"create", "write", "chmod", "rename", "remove"}, event.Type) {
				return errors.New("invalid file event")
			}
			emit(event)
		case "overflow":
			emit(FileEvent{Type: "overflow", Dropped: true})
		case "error":
			return errors.New("file watch failed")
		}
		kind = ""
		data.Reset()
	}
	if err := scanner.Err(); err != nil {
		return err
	}
	if kind != "" || data.Len() > 0 {
		return io.ErrUnexpectedEOF
	}
	return nil
}
