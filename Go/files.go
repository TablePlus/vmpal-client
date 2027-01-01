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

// Upload copies a directory's contents into destination (default /workspace).
// A file keeps its name in /workspace or any destination ending with /.
// Otherwise destination is the new file path.
func (s *Sandbox) Upload(ctx context.Context, source, destination string) error {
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
		return s.uploadToolbox(ctx, item, folder, name, info)
	}
	return s.packAndPut(ctx, item, name, "archive", folder)
}

func (s *Sandbox) packAndPut(ctx context.Context, item, name, resource, folder string) error {
	reader, writer := io.Pipe()
	done := make(chan error, 1)
	go func() {
		err := Pack(writer, item, name)
		writer.CloseWithError(err)
		done <- err
	}()
	err := s.put(ctx, resource, folder, reader)
	// A refusal can arrive before the server reads the request body.
	reader.Close()
	packErr := <-done
	if err != nil {
		return err
	}
	return packErr
}

// Download copies a file or directory to a local path. Existing directories
// are merged, replacing matching files and leaving other children intact.
func (s *Sandbox) Download(ctx context.Context, source, destination string) error {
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
	ctx, cancel := context.WithTimeout(ctx, 10*time.Minute)
	defer cancel()
	if err := s.downloadTo(ctx, source, staging); err != nil {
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
