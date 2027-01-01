package vmpal

import (
	"context"
	"errors"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

type FilePermissionsOptions struct {
	Mode         string // An octal string, for example "755".
	Owner, Group string
}

var octalMode = regexp.MustCompile("^[0-7]{1,4}$")

// Chmod changes mode, owner, group, or any combination of the three.
func (s *Sandbox) Chmod(ctx context.Context, path string, opts *FilePermissionsOptions) error {
	q, err := filePathQuery(path)
	if err != nil {
		return err
	}
	if opts == nil || *opts == (FilePermissionsOptions{}) {
		return errors.New("specify mode, owner or group")
	}
	if opts.Mode != "" {
		if !octalMode.MatchString(opts.Mode) {
			return errors.New("provide an octal mode such as 755")
		}
		q.Set("mode", opts.Mode)
	}
	for key, value := range map[string]string{"owner": opts.Owner, "group": opts.Group} {
		if value != "" {
			if len(value) > 4096 || strings.ContainsRune(value, 0) || !utf8.ValidString(value) {
				return errors.New("invalid file owner or group")
			}
			q.Set(key, value)
		}
	}
	return s.fileAPI(ctx, "POST", "/files/permissions", q, nil, nil)
}

type FileReplaceResult struct {
	File    string
	Success bool
	Error   string
}

// Replace replaces literal text in each file. Check each result for partial failures.
func (s *Sandbox) Replace(ctx context.Context, files []string, pattern, value string) ([]FileReplaceResult, error) {
	names, err := batchPaths(files)
	if err != nil {
		return nil, err
	}
	if pattern == "" || !utf8.ValidString(pattern) || !utf8.ValidString(value) {
		return nil, errors.New("provide a nonempty search string and a replacement string")
	}
	body := map[string]any{"files": names, "pattern": pattern, "newValue": value}
	var rows []struct {
		File    string
		Success *bool
		Error   string
	}
	if err := s.fileAPI(ctx, "POST", "/files/replace", nil, body, &rows); err != nil {
		return nil, err
	}
	if len(rows) != len(names) {
		return nil, errors.New("incomplete file replacement response")
	}
	results := make([]FileReplaceResult, len(rows))
	for i, row := range rows {
		if row.File != names[i] || row.Success == nil {
			return nil, errors.New("invalid file replacement response")
		}
		results[i] = FileReplaceResult{File: row.File, Success: *row.Success, Error: row.Error}
	}
	return results, nil
}

type SignedFileLinkOptions struct {
	ExpiresIn time.Duration // Whole seconds up to seven days. Zero defaults to one minute.
}

// SignedFileLink grants temporary access to a single file. Keep URL private.
type SignedFileLink struct {
	URL, Method, Path string
	ExpiresAt         time.Time
}

func (SignedFileLink) String() string     { return "vmpal.SignedFileLink{redacted}" }
func (l SignedFileLink) GoString() string { return l.String() }

var fileLinkSignature = regexp.MustCompile("^[a-zA-Z0-9_-]+$")

func (s *Sandbox) signedFile(ctx context.Context, path, method string, opts *SignedFileLinkOptions) (*SignedFileLink, error) {
	if err := s.checkFileAPI(); err != nil {
		return nil, err
	}
	name, err := checkedPath(path)
	if err != nil {
		return nil, err
	}
	ttl := time.Minute
	if opts != nil && opts.ExpiresIn != 0 {
		ttl = opts.ExpiresIn
	}
	if ttl < time.Second || ttl > 7*24*time.Hour || ttl%time.Second != 0 {
		return nil, errors.New("file link lifetime must be 1 to 604800 whole seconds")
	}
	expires := time.Now().UTC().Add(ttl).Truncate(time.Second)
	body := map[string]any{"path": name, "method": method, "expires_at": expires}
	var data struct {
		Method, Path, Signature string
		ExpiresAt               time.Time `json:"expires_at"`
	}
	if err := s.call(ctx, "POST", "/files/sign", nil, body, &data, false); err != nil {
		return nil, err
	}
	if name != data.Path || method != data.Method || !data.ExpiresAt.Equal(expires) || !fileLinkSignature.MatchString(data.Signature) {
		return nil, errors.New("invalid signed file link")
	}
	// Keep the configured origin and Fleet prefix even if the server returns an internal URL.
	route := "/files/download"
	if method == "POST" {
		route = "/files/upload"
	}
	q := url.Values{"path": {name}, "expires": {strconv.FormatInt(expires.Unix(), 10)}, "signature": {data.Signature}}
	link := strings.TrimRight(s.client.URL, "/") + s.toolbox + route + "?" + q.Encode()
	return &SignedFileLink{URL: link, Method: method, Path: name, ExpiresAt: expires}, nil
}

// PresignedDownloadURL returns a temporary GET link usable without the client key.
func (s *Sandbox) PresignedDownloadURL(ctx context.Context, path string, opts *SignedFileLinkOptions) (*SignedFileLink, error) {
	return s.signedFile(ctx, path, "GET", opts)
}

// PresignedUploadURL returns a temporary POST link. Send multipart/form-data with a part named file.
func (s *Sandbox) PresignedUploadURL(ctx context.Context, path string, opts *SignedFileLinkOptions) (*SignedFileLink, error) {
	return s.signedFile(ctx, path, "POST", opts)
}
