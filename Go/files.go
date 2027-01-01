package vmpal

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"os"
	"path"
	"path/filepath"
	"strings"
	"time"
)

// ReadFile reads one file. Sandbox paths are absolute or relative to /workspace.
func (s *Sandbox) ReadFile(ctx context.Context, path string) ([]byte, error) {
	ctx, cancel := context.WithTimeout(ctx, 10*time.Minute)
	defer cancel()
	body, err := s.transfer(ctx, http.MethodGet, "file", path, nil)
	if err != nil {
		return nil, err
	}
	defer body.Close()
	data, err := io.ReadAll(transferReader{body})
	if err != nil {
		return nil, err
	}
	return data, nil
}

type transferReader struct{ io.Reader }

func (r transferReader) Read(p []byte) (int, error) {
	n, err := r.Reader.Read(p)
	if err != nil && err != io.EOF {
		return n, fmt.Errorf("the connection to VMPal dropped: %w", err)
	}
	return n, err
}

func (s *Sandbox) put(ctx context.Context, resource, path string, data io.Reader) error {
	ctx, cancel := context.WithTimeout(ctx, 10*time.Minute)
	defer cancel()
	body, err := s.transfer(ctx, http.MethodPut, resource, path, data)
	if err != nil {
		return err
	}
	defer body.Close()
	_, err = io.Copy(io.Discard, transferReader{body})
	return err
}

// WriteFile replaces a file in the sandbox, creating its parent folders.
func (s *Sandbox) WriteFile(ctx context.Context, path string, data []byte) error {
	return s.put(ctx, "file", path, bytes.NewReader(data))
}

// TransferOptions configures Upload or Download. Cancel the operation through ctx.
type TransferOptions struct {
	// OnProgress runs synchronously with the cumulative payload bytes streamed.
	// Counts include tar metadata for archives and exclude multipart framing.
	// An empty payload reports zero once.
	OnProgress func(int64)
}

type transferProgress struct {
	ctx    context.Context
	report func(int64)
	total  int64
}

func newTransfer(ctx context.Context, options []TransferOptions) (*transferProgress, error) {
	if len(options) > 1 {
		return nil, errors.New("supply at most one TransferOptions")
	}
	p := &transferProgress{ctx: ctx}
	if len(options) == 1 {
		p.report = options[0].OnProgress
	}
	return p, ctx.Err()
}

// Count bytes as they pass through the upload pipe or download reader.
func (p *transferProgress) Write(b []byte) (int, error) {
	if err := p.ctx.Err(); err != nil {
		return 0, err
	}
	if len(b) > 0 && p.report != nil {
		p.total += int64(len(b))
		p.report(p.total)
	}
	return len(b), p.ctx.Err()
}

func (p *transferProgress) finish() error {
	if p.total == 0 && p.report != nil && p.ctx.Err() == nil {
		p.report(0)
	}
	return p.ctx.Err()
}

// Upload copies a directory's contents into destination (default /workspace).
// A file keeps its name in /workspace or any destination ending with /.
// Otherwise destination is the new file path.
func (s *Sandbox) Upload(ctx context.Context, source, destination string, options ...TransferOptions) error {
	progress, err := newTransfer(ctx, options)
	if err != nil {
		return err
	}
	if destination == "" {
		destination = "/workspace"
	}
	if s.toolbox != "" {
		if _, err := absolute(destination); err != nil {
			return err
		}
	}
	// Resolve only the selected item. Links inside an uploaded tree stay links.
	item, err := filepath.EvalSymlinks(source)
	if err != nil {
		return err
	}
	info, err := os.Stat(item)
	if err != nil {
		return err
	}
	folder, name := destination, ""
	if !info.IsDir() {
		target := path.Clean(destination)
		if !path.IsAbs(target) {
			target = path.Join("/workspace", target)
		}
		if target == "/workspace" || strings.HasSuffix(destination, "/") {
			folder, name = target, filepath.Base(source)
		} else {
			folder, name = path.Dir(target), path.Base(target)
			if target == "/" {
				return errors.New("destination must name a file or end with /")
			}
		}
	}
	if s.toolbox != "" {
		return s.uploadToolbox(ctx, item, folder, name, info, progress)
	}
	return s.streamUpload(ctx, "archive", folder, progress, func(w io.Writer) error {
		return Pack(w, item, name)
	})
}

// Write on the caller's goroutine. net/http can read a request body even
// after returning a refusal, but no callback may run after Upload returns.
func (s *Sandbox) streamUpload(ctx context.Context, resource, target string, progress *transferProgress, write func(io.Writer) error) error {
	reader, writer := io.Pipe()
	defer writer.CloseWithError(io.ErrClosedPipe)
	done := make(chan error, 1)
	go func() {
		err := s.put(ctx, resource, target, reader)
		reader.CloseWithError(err)
		done <- err
	}()
	writeErr := write(io.MultiWriter(writer, progress))
	if writeErr == nil {
		writeErr = progress.finish()
	}
	writer.CloseWithError(writeErr)
	err := <-done
	if ctx.Err() != nil {
		return ctx.Err()
	}
	if err != nil {
		return err
	}
	return writeErr
}

// Download copies a file or directory to a local path. Existing directories
// are merged, replacing matching files and leaving other children intact.
func (s *Sandbox) Download(ctx context.Context, source, destination string, options ...TransferOptions) error {
	ctx, cancel := context.WithTimeout(ctx, 10*time.Minute)
	defer cancel()
	progress, err := newTransfer(ctx, options)
	if err != nil {
		return err
	}
	target, err := filepath.Abs(destination)
	if err != nil {
		return err
	}
	parent := filepath.Dir(target)
	if err := os.MkdirAll(parent, 0755); err != nil {
		return err
	}
	staging, err := os.MkdirTemp(parent, ".vmpal-copy-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(staging)
	err = s.downloadTo(ctx, source, staging, progress)
	if ctx.Err() != nil {
		return ctx.Err()
	}
	if err != nil {
		return err
	}
	if err := progress.finish(); err != nil {
		return err
	}
	items, err := os.ReadDir(staging)
	if err != nil {
		return err
	}
	if len(items) != 1 {
		return fmt.Errorf("expected one item in the archive for %q, nothing was copied", source)
	}
	var moves []archiveMove
	if err := planMerge(filepath.Join(staging, items[0].Name()), target, &moves); err != nil {
		return err
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	for _, m := range moves {
		if err := os.Rename(m.from, m.to); err != nil {
			return err
		}
	}
	return nil
}

type archiveMove struct{ from, to string }

// Check all conflicts before moving anything. A local symlink may have
// come from an earlier download and must never be followed into a directory.
func planMerge(from, to string, moves *[]archiveMove) error {
	existing, err := os.Lstat(to)
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	if existing != nil {
		incoming, err := os.Lstat(from)
		if err != nil {
			return err
		}
		if existing.IsDir() != incoming.IsDir() {
			return fmt.Errorf("directory conflict at %q, nothing was copied", to)
		}
		if existing.IsDir() {
			children, err := os.ReadDir(from)
			if err != nil {
				return err
			}
			for _, child := range children {
				if err := planMerge(filepath.Join(from, child.Name()), filepath.Join(to, child.Name()), moves); err != nil {
					return err
				}
			}
			return nil
		}
	}
	*moves = append(*moves, archiveMove{from, to})
	return nil
}
