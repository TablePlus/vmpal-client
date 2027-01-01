package vmpal

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/url"
	"strconv"
	"strings"
	"unicode/utf8"
)

const (
	maxFileResponse = 16 << 20
	maxBatchEntries = 128
)

func (s *Sandbox) checkFileAPI() error {
	if s == nil || s.toolbox == "" || s.client == nil || !s.client.keyed {
		return errors.New("advanced file and Git operations require a Linux image sandbox with a Settings or Fleet client key")
	}
	return nil
}

func checkedPath(name string) (string, error) {
	resolved, err := absolute(name)
	if err != nil || !utf8.ValidString(name) || len(name) > 4096 || len(resolved) > 4096 {
		return "", errors.New("invalid sandbox path")
	}
	return resolved, nil
}

func filePathQuery(name string) (url.Values, error) {
	p, err := checkedPath(name)
	if err != nil {
		return nil, err
	}
	return url.Values{"path": {p}}, nil
}

func readFileAnswer(r io.Reader, out any) error {
	data, err := io.ReadAll(io.LimitReader(r, maxFileResponse+1))
	if err != nil {
		return err
	}
	if len(data) > maxFileResponse {
		return errors.New("sandbox response exceeds 16 MiB")
	}
	if out == nil {
		return nil
	}
	return json.Unmarshal(data, out)
}

// Metadata, Git and search responses have a size limit. Never replay mutations.
func (s *Sandbox) fileAPI(ctx context.Context, method, route string, q url.Values, body, out any) error {
	if err := s.checkFileAPI(); err != nil {
		return err
	}
	var payload []byte
	if body != nil {
		data, err := json.Marshal(body)
		if err != nil {
			return err
		}
		payload = data
	}
	r, err := s.client.open(ctx, method, s.toolbox+route, q, payload, nil)
	if err != nil {
		return err
	}
	defer r.Close()
	return readFileAnswer(r, out)
}

// FileInfo describes an item in a Linux image. Path is absolute and Permissions is octal.
type FileInfo struct {
	Name        string `json:"name"`
	Path        string `json:"path"`
	Size        int64  `json:"size"`
	IsDir       bool   `json:"isDir"`
	Mode        string `json:"mode"`
	Permissions string `json:"permissions"`
	Owner       string `json:"owner"`
	Group       string `json:"group"`
	ModTime     string `json:"modTime"`
	ModifiedAt  string `json:"modifiedAt"`
}

// ListFiles lists entries up to depth levels below folder. Use 1 for immediate children.
func (s *Sandbox) ListFiles(ctx context.Context, folder string, depth int) ([]FileInfo, error) {
	q, err := filePathQuery(folder)
	if err != nil {
		return nil, err
	}
	if depth < 1 || depth > 256 {
		return nil, errors.New("depth must be between 1 and 256")
	}
	q.Set("depth", strconv.Itoa(depth))
	var out []FileInfo
	if err := s.fileAPI(ctx, "GET", "/files", q, nil, &out); err != nil {
		return nil, err
	}
	return out, nil
}

// Stat returns file or directory metadata.
func (s *Sandbox) Stat(ctx context.Context, name string) (*FileInfo, error) {
	q, err := filePathQuery(name)
	if err != nil {
		return nil, err
	}
	var out FileInfo
	if err = s.fileAPI(ctx, "GET", "/files/info", q, nil, &out); err != nil {
		return nil, err
	}
	return &out, nil
}

// Mkdir creates the directory and any missing parents.
func (s *Sandbox) Mkdir(ctx context.Context, folder string) error {
	q, err := filePathQuery(folder)
	if err != nil {
		return err
	}
	return s.fileAPI(ctx, "POST", "/files/folder", q, nil, nil)
}

// Move moves an entry to a new path. An existing destination is a conflict.
func (s *Sandbox) Move(ctx context.Context, source, destination string) error {
	from, err := checkedPath(source)
	if err != nil {
		return err
	}
	to, err := checkedPath(destination)
	if err != nil {
		return err
	}
	if from == "/" || to == "/" {
		return errors.New("cannot move the sandbox root")
	}
	return s.fileAPI(ctx, "POST", "/files/move", url.Values{"source": {from}, "destination": {to}}, nil, nil)
}

// Remove deletes a file. Removing a directory requires recursive=true.
func (s *Sandbox) Remove(ctx context.Context, name string, recursive bool) error {
	q, err := filePathQuery(name)
	if err != nil {
		return err
	}
	if q.Get("path") == "/" {
		return errors.New("cannot remove the sandbox root")
	}
	q.Set("recursive", strconv.FormatBool(recursive))
	return s.fileAPI(ctx, "DELETE", "/files", q, nil, nil)
}

// FileMatch describes a line containing the search text. Line numbers start at 1.
type FileMatch struct {
	File    string `json:"file"`
	Line    int    `json:"line"`
	Content string `json:"content"`
}

type GrepResult struct {
	Items   []FileMatch `json:"items"`
	Skipped []string    `json:"skipped"`
}
type GlobResult struct {
	Files   []string `json:"files"`
	Skipped []string `json:"skipped"`
}

func (s *Sandbox) searchFiles(ctx context.Context, route, folder, pattern string, result any) error {
	q, err := filePathQuery(folder)
	if err != nil {
		return err
	}
	if pattern == "" || len(pattern) > 4096 || !utf8.ValidString(pattern) || strings.ContainsRune(pattern, 0) {
		return errors.New("expected a nonempty search pattern of at most 4096 bytes")
	}
	q.Set("pattern", pattern)
	return s.fileAPI(ctx, "GET", route, q, nil, result)
}

// Grep searches text files recursively for a literal substring.
func (s *Sandbox) Grep(ctx context.Context, folder, pattern string) (*GrepResult, error) {
	var result GrepResult
	if err := s.searchFiles(ctx, "/files/find", folder, pattern, &result); err != nil {
		return nil, err
	}
	return &result, nil
}

// Glob searches recursively for matching base names, for example "*.go".
func (s *Sandbox) Glob(ctx context.Context, folder, pattern string) (*GlobResult, error) {
	var result GlobResult
	if err := s.searchFiles(ctx, "/files/search", folder, pattern, &result); err != nil {
		return nil, err
	}
	return &result, nil
}
