package vmpal

import (
	"archive/tar"
	"bytes"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"
)

func sampleArchive(t *testing.T, headers ...tar.Header) []byte {
	t.Helper()
	var out bytes.Buffer
	tw := tar.NewWriter(&out)
	for _, h := range headers {
		if h.Typeflag == tar.TypeReg || h.Typeflag == tar.TypeRegA {
			h.Size = 4
		}
		if err := tw.WriteHeader(&h); err != nil {
			t.Fatal(err)
		}
		if h.Size > 0 {
			if _, err := io.WriteString(tw, "data"); err != nil {
				t.Fatal(err)
			}
		}
	}
	if err := tw.Close(); err != nil {
		t.Fatal(err)
	}
	return out.Bytes()
}

func TestPackRoundTrip(t *testing.T) {
	source, dest := t.TempDir(), t.TempDir()
	folder := filepath.Join(source, "日本")
	if err := os.Mkdir(folder, 0755); err != nil {
		t.Fatal(err)
	}
	long := strings.Repeat("f", 160)
	data := bytes.Repeat([]byte{0, 0xff, 1}, 100001)
	item := filepath.Join(folder, long)
	if err := os.WriteFile(item, data, 0755); err != nil {
		t.Fatal(err)
	}
	mtime := time.Unix(1600000000, 0)
	if err := os.Chtimes(item, mtime, mtime); err != nil {
		t.Fatal(err)
	}
	if runtime.GOOS != "windows" {
		// Set the fixture's exact mode independently of the caller's umask.
		if err := os.Chmod(item, 0755); err != nil {
			t.Fatal(err)
		}
		if err := os.Symlink(long, filepath.Join(folder, "link")); err != nil {
			t.Fatal(err)
		}
	}
	var stream bytes.Buffer
	if err := Pack(&stream, source, ""); err != nil {
		t.Fatal(err)
	}
	if err := Unpack(&stream, dest); err != nil {
		t.Fatal(err)
	}
	got := filepath.Join(dest, "日本", long)
	contents, err := os.ReadFile(got)
	if err != nil || !bytes.Equal(contents, data) {
		t.Fatalf("round trip failed: %v", err)
	}
	info, err := os.Stat(got)
	if err != nil || !info.ModTime().Equal(mtime) {
		t.Fatalf("mtime was not preserved: %v %v", info, err)
	}
	if runtime.GOOS != "windows" {
		if info.Mode().Perm() != 0755 {
			t.Fatal(info.Mode())
		}
		if to, err := os.Readlink(filepath.Join(dest, "日本", "link")); err != nil || to != long {
			t.Fatalf("link target %q: %v", to, err)
		}
	}
}

func TestUnpackRejectsUnsafePaths(t *testing.T) {
	dir := t.TempDir()
	outside := filepath.Join(dir, "outside")
	if err := os.Mkdir(outside, 0700); err != nil {
		t.Fatal(err)
	}
	victim := filepath.Join(outside, "victim")
	if err := os.WriteFile(victim, []byte("safe"), 0600); err != nil {
		t.Fatal(err)
	}
	link := tar.Header{Name: "way", Typeflag: tar.TypeSymlink, Linkname: "../outside"}
	for name, headers := range map[string][]tar.Header{
		"absolute":             {{Name: filepath.ToSlash(victim)}},
		"parent":               {{Name: "a/../../outside/victim"}},
		"symlink parent":       {link, {Name: "way/new"}},
		"symlink leaf":         {link, {Name: "way"}},
		"directory alias":      {link, {Name: "way", Typeflag: tar.TypeDir}},
		"hardlink outside":     {{Name: "bad", Typeflag: tar.TypeLink, Linkname: "../outside/victim"}},
		"hardlink via symlink": {link, {Name: "bad", Typeflag: tar.TypeLink, Linkname: "way/victim"}},
		"hardlink to symlink":  {link, {Name: "bad", Typeflag: tar.TypeLink, Linkname: "way"}},
		"duplicate":            {{Name: "twice"}, {Name: "twice"}},
	} {
		t.Run(name, func(t *testing.T) {
			dest, err := os.MkdirTemp(dir, "extract-")
			if err != nil {
				t.Fatal(err)
			}
			if err := Unpack(bytes.NewReader(sampleArchive(t, headers...)), dest); err == nil {
				t.Fatal("accepted unsafe member")
			}
			if files, err := os.ReadDir(outside); err != nil || len(files) != 1 {
				t.Fatalf("outside tree changed: %v %v", files, err)
			}
			if data, err := os.ReadFile(victim); err != nil || string(data) != "safe" {
				t.Fatalf("victim changed: %q %v", data, err)
			}
		})
	}
}

func TestUnpackHardLinkIsACopy(t *testing.T) {
	dest := t.TempDir()
	data := sampleArchive(t, tar.Header{Name: "one", Mode: 0600}, tar.Header{Name: "two", Typeflag: tar.TypeLink, Linkname: "one"})
	if err := Unpack(bytes.NewReader(data), dest); err != nil {
		t.Fatal(err)
	}
	one, err := os.Stat(filepath.Join(dest, "one"))
	if err != nil {
		t.Fatal(err)
	}
	two, err := os.Stat(filepath.Join(dest, "two"))
	if err != nil || os.SameFile(one, two) {
		t.Fatalf("wanted independent files: %v", err)
	}
}

func TestUnpackCaseCollisions(t *testing.T) {
	probe := t.TempDir()
	if err := os.Mkdir(filepath.Join(probe, "Name"), 0700); err != nil {
		t.Fatal(err)
	}
	_, alias := os.Stat(filepath.Join(probe, "name"))
	for _, suffix := range []string{"", "/file"} {
		data := sampleArchive(t, tar.Header{Name: "Name" + suffix, Mode: 0600}, tar.Header{Name: "name" + suffix, Mode: 0600})
		err := Unpack(bytes.NewReader(data), t.TempDir())
		if alias == nil && (err == nil || !strings.Contains(err.Error(), "case")) {
			t.Fatalf("wanted case collision: %v", err)
		}
		if os.IsNotExist(alias) && err != nil {
			t.Fatal(err)
		}
	}
}

func TestUnpackDamaged(t *testing.T) {
	data := sampleArchive(t, tar.Header{Name: "file", Mode: 0600})
	for _, size := range []int{0, 20, 512, 514, 1024, len(data) - 512} {
		if err := Unpack(bytes.NewReader(data[:size]), t.TempDir()); err == nil || !strings.Contains(err.Error(), "damaged") {
			t.Fatalf("cut at %d: %v", size, err)
		}
	}
	data[0] ^= 1
	if err := Unpack(bytes.NewReader(data), t.TempDir()); err == nil || !strings.Contains(err.Error(), "damaged") {
		t.Fatalf("bad checksum: %v", err)
	}
}
