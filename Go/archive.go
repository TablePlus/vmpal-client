package vmpal

import (
	"archive/tar"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"strings"
	"time"
)

// Pack writes source as name in an uncompressed tar stream. With an empty
// name it writes a directory's contents without changing the parent mode.
func Pack(w io.Writer, source, name string) error {
	if name != "" && (!fs.ValidPath(name) || name == ".") {
		return fmt.Errorf("invalid archive name %q", name)
	}
	tw := tar.NewWriter(w)
	err := filepath.WalkDir(source, func(item string, entry fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if item == source && name == "" {
			if !entry.IsDir() {
				return fmt.Errorf("a file needs an archive name")
			}
			return nil
		}
		rel, err := filepath.Rel(source, item)
		if err != nil {
			return err
		}
		info, err := entry.Info()
		if err != nil {
			return err
		}
		h := &tar.Header{
			Name: path.Join(name, filepath.ToSlash(rel)), Mode: int64(info.Mode().Perm()),
			ModTime: info.ModTime(), Format: tar.FormatGNU,
		}
		switch {
		case info.IsDir():
			h.Typeflag, h.Name = tar.TypeDir, h.Name+"/"
		case info.Mode()&fs.ModeSymlink != 0:
			h.Typeflag = tar.TypeSymlink
			h.Linkname, err = os.Readlink(item)
			if err != nil {
				return err
			}
		case info.Mode().IsRegular():
			file, err := os.Open(item)
			if err != nil {
				return err
			}
			defer file.Close()
			opened, err := file.Stat()
			if err != nil {
				return err
			}
			if !os.SameFile(info, opened) {
				return fmt.Errorf("%s changed while it was copied", item)
			}
			h.Typeflag, h.Size = tar.TypeReg, opened.Size()
			if err := tw.WriteHeader(h); err != nil {
				return err
			}
			_, err = io.CopyN(tw, file, h.Size)
			return err
		default:
			return nil
		}
		return tw.WriteHeader(h)
	})
	if err != nil {
		return err
	}
	return tw.Close()
}

// archive/tar also accepts EOF without the two end blocks. Require them to
// avoid installing a partial download cut at a file boundary.
type archiveInput struct {
	io.Reader
	n   int64
	err error
}

func (r *archiveInput) Read(p []byte) (int, error) {
	if r.err != nil {
		return 0, r.err
	}
	n, err := r.Reader.Read(p)
	r.n += int64(n)
	r.err = err
	return n, err
}

// Unpack extracts an untrusted tar stream into an empty, private directory.
// Use a fresh directory and discard its contents if extraction fails.
func Unpack(r io.Reader, destination string) error {
	info, err := os.Lstat(destination)
	if err != nil {
		return err
	}
	if !info.IsDir() {
		return fmt.Errorf("%s must be a directory", destination)
	}
	items, err := os.ReadDir(destination)
	if err != nil {
		return err
	}
	if len(items) != 0 {
		return fmt.Errorf("%s must be empty", destination)
	}
	input := &archiveInput{Reader: r}
	tr := tar.NewReader(input)
	tree := archiveTree{root: destination, dirs: make(map[string]fs.FileMode)}
	for {
		before := input.n
		h, err := tr.Next()
		if err == io.EOF {
			if input.n-before < 1024 {
				return damagedArchive(io.ErrUnexpectedEOF)
			}
			break
		}
		if err != nil {
			return damagedArchive(err)
		}
		if err := tree.extract(h, tr); err != nil {
			switch {
			case errors.Is(err, fs.ErrExist):
				return fmt.Errorf("%q is a duplicate or differs only in case from another name on this drive, nothing was copied", h.Name)
			case errors.Is(err, io.ErrUnexpectedEOF):
				return damagedArchive(err)
			}
			return err
		}
	}
	// The HTTP stream may be cut even when its last complete chunk ends the tar.
	if _, err := io.Copy(io.Discard, input); err != nil {
		return err
	}
	for dir, mode := range tree.dirs {
		if err := os.Chmod(dir, mode|0700); err != nil {
			return err
		}
	}
	return nil
}

func damagedArchive(err error) error {
	return fmt.Errorf("the sandbox's archive was damaged, nothing was copied: %w", err)
}

type archiveTree struct {
	root string
	dirs map[string]fs.FileMode
}

// Only descend into directories we created. A link or case alias in their
// place fails Mkdir, even if it would resolve to a directory inside the tree.
func (tree *archiveTree) place(name string, directory bool) (string, error) {
	local, err := filepath.Localize(path.Clean(name))
	if err != nil || strings.HasPrefix(name, "/") || strings.Contains("/"+name+"/", "/../") ||
		strings.ContainsRune(name, 0) || name == "" || (local == "." && !directory) {
		return "", fmt.Errorf("unsafe archive name %q, nothing was copied", name)
	}
	if local == "." {
		return tree.root, nil
	}
	p := tree.root
	parts := strings.Split(local, string(filepath.Separator))
	for i, part := range parts {
		p = filepath.Join(p, part)
		if i == len(parts)-1 && !directory {
			break
		}
		if _, ok := tree.dirs[p]; !ok {
			if err := os.Mkdir(p, 0700); err != nil {
				return "", err
			}
			tree.dirs[p] = 0755
		}
	}
	return p, nil
}

func (tree *archiveTree) extract(h *tar.Header, r io.Reader) error {
	if h.Typeflag == tar.TypeXGlobalHeader {
		return nil
	}
	target, err := tree.place(h.Name, h.Typeflag == tar.TypeDir)
	if err != nil {
		return err
	}
	mode := fs.FileMode(h.Mode).Perm()
	switch h.Typeflag {
	case tar.TypeDir:
		if target != tree.root {
			tree.dirs[target] = mode
		}
		return nil
	case tar.TypeSymlink:
		return os.Symlink(h.Linkname, target)
	case tar.TypeLink:
		// Keep copies independent, and never open an archive symlink as a source.
		source, err := tree.place(h.Linkname, false)
		if err != nil {
			return err
		}
		info, err := os.Lstat(source)
		if err != nil || !info.Mode().IsRegular() {
			return fmt.Errorf("invalid hard link to %q, nothing was copied", h.Linkname)
		}
		file, err := os.Open(source)
		if err != nil {
			return err
		}
		defer file.Close()
		return writeArchiveFile(target, file, info.Mode().Perm(), info.ModTime())
	case tar.TypeReg, tar.TypeRegA, tar.TypeCont:
		return writeArchiveFile(target, r, mode, h.ModTime)
	default:
		return nil
	}
}

func writeArchiveFile(target string, r io.Reader, mode fs.FileMode, mtime time.Time) error {
	file, err := os.OpenFile(target, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	_, err = io.Copy(file, r)
	if err == nil {
		err = file.Chmod(mode)
	}
	if closeErr := file.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return err
	}
	return os.Chtimes(target, mtime, mtime)
}
