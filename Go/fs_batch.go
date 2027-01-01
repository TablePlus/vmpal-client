package vmpal

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"mime"
	"mime/multipart"
	"net/url"
	"slices"
)

type BulkReadResult struct {
	Files  map[string][]byte
	Errors map[string]string
}
type WrittenFile struct {
	Path  string `json:"path"`
	Bytes int64  `json:"bytes"`
}
type BulkWriteResult struct {
	Files  []WrittenFile `json:"files"`
	Errors []string      `json:"errors"`
}

func batchPaths(paths []string) ([]string, error) {
	if len(paths) == 0 || len(paths) > maxBatchEntries {
		return nil, errors.New("a batch must have 1 to 128 files")
	}
	out := make([]string, len(paths))
	seen := map[string]bool{}
	for i, name := range paths {
		p, err := checkedPath(name)
		if err != nil {
			return nil, err
		}
		if seen[p] {
			return nil, errors.New("duplicate path in file batch")
		}
		seen[p] = true
		out[i] = p
	}
	return out, nil
}

// ReadMany reads up to 128 files (16 MiB combined) in one request. Check
// Errors for any failed reads. Both maps are keyed by absolute sandbox path.
func (s *Sandbox) ReadMany(ctx context.Context, paths []string) (*BulkReadResult, error) {
	if err := s.checkFileAPI(); err != nil {
		return nil, err
	}
	names, err := batchPaths(paths)
	if err != nil {
		return nil, err
	}
	payload, err := json.Marshal(map[string][]string{"paths": names})
	if err != nil {
		return nil, err
	}
	response, err := s.client.openResponse(ctx, "POST", s.toolbox+"/files/bulk-download", nil, payload, nil)
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	kind, params, err := mime.ParseMediaType(response.Header.Get("Content-Type"))
	if err != nil || kind != "multipart/form-data" || len(params["boundary"]) == 0 || len(params["boundary"]) > 70 {
		return nil, errors.New("invalid batch Content-Type")
	}
	// Bound header overhead too, including encoded UTF-8 filenames.
	parts := multipart.NewReader(io.LimitReader(response.Body, maxFileResponse+(3<<20)), params["boundary"])
	out := &BulkReadResult{Files: map[string][]byte{}, Errors: map[string]string{}}
	remaining := int64(maxFileResponse)
	for {
		part, err := parts.NextRawPart()
		if err == io.EOF {
			break
		}
		if err != nil {
			return nil, err
		}
		// FileName() strips directories, but these are paths inside the sandbox.
		disposition, fields, err := mime.ParseMediaType(part.Header.Get("Content-Disposition"))
		name, which := fields["filename"], fields["name"]
		_, seen := out.Files[name]
		if err != nil || disposition != "form-data" || !slices.Contains(names, name) || out.Errors[name] != "" || (seen && which != "error") {
			return nil, errors.New("invalid or unexpected part in bulk download")
		}
		switch which {
		case "file":
			data, err := io.ReadAll(io.LimitReader(part, remaining+1))
			if err != nil {
				return nil, err
			}
			remaining -= int64(len(data))
			if remaining < 0 {
				return nil, errors.New("batch download exceeds 16 MiB")
			}
			out.Files[name] = data
		case "error":
			var problem struct{ Path, Message string }
			if err := readFileAnswer(io.LimitReader(part, 65537), &problem); err != nil || problem.Message == "" || problem.Path != name {
				return nil, errors.New("invalid file error in bulk download")
			}
			// A guest read can fail after it began streaming a file.
			delete(out.Files, name)
			out.Errors[name] = problem.Message
		default:
			return nil, errors.New("unknown part in bulk download")
		}
	}
	if len(out.Files)+len(out.Errors) != len(names) {
		return nil, errors.New("incomplete batch download")
	}
	return out, nil
}

// WriteMany uploads up to 128 files (16 MiB combined). Files are replaced
// atomically one at a time. Check Errors for partial failures.
func (s *Sandbox) WriteMany(ctx context.Context, files map[string][]byte) (*BulkWriteResult, error) {
	if err := s.checkFileAPI(); err != nil {
		return nil, err
	}
	if len(files) > maxBatchEntries {
		return nil, errors.New("a batch supports at most 128 files")
	}
	var paths []string
	remaining := maxFileResponse
	for path, data := range files {
		if len(data) > remaining {
			return nil, errors.New("batch upload exceeds 16 MiB")
		}
		remaining -= len(data)
		paths = append(paths, path)
	}
	slices.Sort(paths)
	names, err := batchPaths(paths)
	if err != nil {
		return nil, err
	}
	// Stream each file from its input slice, buffering only multipart headers.
	var headers bytes.Buffer
	writer := multipart.NewWriter(&headers)
	var readers []io.Reader
	sizes := map[string]int64{}
	for i, name := range names {
		data := files[paths[i]]
		sizes[name] = int64(len(data))
		if err := writer.WriteField(fmt.Sprintf("files[%d].path", i), name); err != nil {
			return nil, err
		}
		if _, err := writer.CreateFormFile(fmt.Sprintf("files[%d].file", i), "upload"); err != nil {
			return nil, err
		}
		readers = append(readers, bytes.NewReader(headers.Bytes()), bytes.NewReader(data))
		headers = bytes.Buffer{}
	}
	if err := writer.Close(); err != nil {
		return nil, err
	}
	readers = append(readers, bytes.NewReader(headers.Bytes()))
	stream := &multipartUpload{io.MultiReader(readers...), writer.FormDataContentType()}
	r, err := s.client.open(ctx, "POST", s.toolbox+"/files/bulk-upload", url.Values{"atomic": {"true"}}, nil, stream)
	if err != nil {
		return nil, err
	}
	defer r.Close()
	var result BulkWriteResult
	if err = readFileAnswer(r, &result); err != nil {
		return nil, err
	}
	for _, file := range result.Files {
		if size, ok := sizes[file.Path]; !ok || file.Bytes != size {
			return nil, errors.New("unexpected file or byte count in batch upload reply")
		}
		delete(sizes, file.Path)
	}
	if len(sizes) > 0 && len(result.Errors) == 0 {
		return nil, errors.New("incomplete batch upload")
	}
	return &result, nil
}
