package vmpal

import (
	"bytes"
	"context"
	"crypto/rand"
	"errors"
	"fmt"
	"io"
	"mime/multipart"
	"net/url"
	"os"
	"path"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

func absolute(name string) (string, error) {
	if name == "" || strings.ContainsAny(name, "\r\n\x00") || strings.Contains("/"+name+"/", "/../") {
		return "", errors.New("invalid sandbox path")
	}
	if path.IsAbs(name) {
		return path.Clean(name), nil
	}
	return path.Join("/workspace", name), nil
}

type multipartUpload struct {
	io.Reader
	contentType string
}

// Wrap only the multipart headers in memory. The file itself may be a tar
// stream whose length isn't known until the last entry has been written.
func (s *Sandbox) toolboxFile(ctx context.Context, name string, data io.Reader) (io.ReadCloser, error) {
	target, err := absolute(name)
	if err != nil {
		return nil, err
	}
	q := url.Values{"path": {target}}
	if data == nil {
		return s.client.open(ctx, "GET", s.toolbox+"/files/download", q, nil, nil)
	}
	var envelope bytes.Buffer
	writer := multipart.NewWriter(&envelope)
	if _, err = writer.CreateFormFile("file", "upload"); err != nil {
		return nil, err
	}
	split := envelope.Len()
	if err = writer.Close(); err != nil {
		return nil, err
	}
	stream := io.MultiReader(bytes.NewReader(envelope.Bytes()[:split]), data, bytes.NewReader(envelope.Bytes()[split:]))
	q.Set("atomic", "true")
	return s.client.open(ctx, "POST", s.toolbox+"/files/upload", q, nil, &multipartUpload{stream, writer.FormDataContentType()})
}

func (s *Sandbox) cleanupArchive(ctx context.Context, name string) {
	cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 10*time.Second)
	defer cancel()
	_ = s.client.call(cleanup, "DELETE", s.toolbox+"/files", url.Values{"path": {name}}, nil, nil, true)
}

func (s *Sandbox) tar(ctx context.Context, args ...string) error {
	_, err := s.Exec(ctx, append([]string{"tar"}, args...), &ExecOptions{Cwd: "/", Check: true})
	if err != nil {
		return fmt.Errorf("directory transfers require tar in the image: %w", err)
	}
	return nil
}

func (s *Sandbox) uploadToolbox(ctx context.Context, item, folder, name string, info os.FileInfo, progress *transferProgress) error {
	dest, err := absolute(folder)
	if err != nil {
		return err
	}
	if !info.IsDir() {
		if !info.Mode().IsRegular() {
			return errors.New("upload a file or a directory")
		}
		file, err := os.Open(item)
		if err != nil {
			return err
		}
		defer file.Close()
		target := path.Join(dest, name)
		err = s.streamUpload(ctx, "file", target, progress, func(w io.Writer) error {
			_, err := io.Copy(w, file)
			return err
		})
		if err != nil {
			return err
		}
		q := url.Values{"path": {target}, "mode": {fmt.Sprintf("%04o", info.Mode().Perm())}}
		return s.client.call(ctx, "POST", s.toolbox+"/files/permissions", q, nil, nil, false)
	}
	scratch := "/tmp/.vmpal-" + rand.Text() + ".tar"
	defer s.cleanupArchive(ctx, scratch)
	err = s.streamUpload(ctx, "file", scratch, progress, func(w io.Writer) error {
		return Pack(w, item, "")
	})
	if err != nil {
		return err
	}
	if err = s.client.call(ctx, "POST", s.toolbox+"/files/folder", url.Values{"path": {dest}}, nil, nil, false); err != nil {
		return err
	}
	return s.tar(ctx, "-xf", scratch, "-C", dest)
}

func (s *Sandbox) downloadTo(ctx context.Context, source, staging string, progress *transferProgress) error {
	target := source
	var meta struct {
		IsDir       bool
		Permissions string
	}
	if s.toolbox != "" {
		var err error
		target, err = absolute(source)
		if err != nil {
			return err
		}
		if err = s.client.call(ctx, "GET", s.toolbox+"/files/info", url.Values{"path": {target}}, nil, &meta, true); err != nil {
			return err
		}
		if meta.IsDir {
			if target == "/" {
				return errors.New("choose a directory inside the sandbox to download")
			}
			scratch := "/tmp/.vmpal-" + rand.Text() + ".tar"
			defer s.cleanupArchive(ctx, scratch)
			if err = s.tar(ctx, "-cf", scratch, "-C", path.Dir(target), "./"+path.Base(target)); err != nil {
				return err
			}
			target = scratch
		}
	}
	body, err := s.transfer(ctx, "GET", "archive", target, nil)
	if err != nil {
		return err
	}
	defer body.Close()
	reader := io.TeeReader(transferReader{body}, progress)
	if s.toolbox == "" || meta.IsDir {
		return Unpack(reader, staging)
	}
	file, err := os.OpenFile(filepath.Join(staging, "file"), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	_, err = io.Copy(file, reader)
	if err == nil && meta.Permissions != "" {
		mode, parseErr := strconv.ParseUint(meta.Permissions, 8, 32)
		if parseErr != nil {
			err = parseErr
		} else {
			err = file.Chmod(os.FileMode(mode) & os.ModePerm)
		}
	}
	return errors.Join(err, file.Close())
}
