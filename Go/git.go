package vmpal

import (
	"context"
	"errors"
	"net/url"
	"regexp"
	"strings"
	"unicode/utf8"
)

// Git runs the guest's git executable. Use an image with Git installed.
type Git struct{ sandbox *Sandbox }

func (s *Sandbox) Git() *Git { return &Git{sandbox: s} }

var gitCommitID = regexp.MustCompile("^[a-fA-F0-9]{4,64}$")

type GitCloneOptions struct {
	Branch   string
	Depth    int
	CommitID string
}

type GitFileStatus struct {
	Name     string `json:"name"`
	Staging  string `json:"staging"`
	Worktree string `json:"worktree"`
	Extra    string `json:"extra"`
}

type GitStatus struct {
	CurrentBranch   string          `json:"currentBranch"`
	BranchPublished bool            `json:"branchPublished"`
	Ahead           int             `json:"ahead"`
	Behind          int             `json:"behind"`
	FileStatus      []GitFileStatus `json:"fileStatus"`
}

// Init creates a repository inside this sandbox.
func (g *Git) Init(ctx context.Context, path string) error {
	folder, err := checkedPath(path)
	if err != nil {
		return err
	}
	return g.sandbox.fileAPI(ctx, "POST", "/git/init", nil, map[string]string{"path": folder}, nil)
}

// Clone accepts a git remote or an existing repository path in the same sandbox.
// Select either a branch or a commit. A zero depth uses Git's default.
func (g *Git) Clone(ctx context.Context, repo, path string, opts *GitCloneOptions) error {
	destination, err := checkedPath(path)
	if err != nil {
		return err
	}
	if strings.TrimSpace(repo) == "" || len(repo) > 4096 || !utf8.ValidString(repo) || strings.ContainsAny(repo, "\x00\r\n") || strings.HasPrefix(repo, "-") {
		return errors.New("invalid Git source")
	}
	if !strings.Contains(repo, ":") {
		if repo, err = checkedPath(repo); err != nil {
			return err
		}
	} else if strings.Contains(repo, "://") {
		u, err := url.Parse(repo)
		if err != nil || (u.User != nil && (u.Scheme == "https" || u.Scheme == "http")) {
			return errors.New("provide a Git URL without embedded HTTP credentials")
		}
	}
	body := map[string]any{"url": repo, "path": destination}
	if opts != nil {
		if opts.Depth < 0 || opts.Depth > 2147483647 ||
			(opts.CommitID != "" && (opts.Branch != "" || !gitCommitID.MatchString(opts.CommitID))) ||
			len(opts.Branch) > 4096 || !utf8.ValidString(opts.Branch) || strings.HasPrefix(opts.Branch, "-") || strings.ContainsAny(opts.Branch, "\x00\r\n") {
			return errors.New("invalid Git clone options: choose a branch or commit and a positive depth")
		}
		if opts.Branch != "" {
			body["branch"] = opts.Branch
		}
		if opts.CommitID != "" {
			body["commit_id"] = opts.CommitID
		}
		if opts.Depth != 0 {
			body["depth"] = opts.Depth
		}
	}
	return g.sandbox.fileAPI(ctx, "POST", "/git/clone", nil, body, nil)
}

// Status reports the branch, upstream distance and changes in the working tree.
func (g *Git) Status(ctx context.Context, path string) (*GitStatus, error) {
	q, err := filePathQuery(path)
	if err != nil {
		return nil, err
	}
	var status GitStatus
	if err = g.sandbox.fileAPI(ctx, "GET", "/git/status", q, nil, &status); err != nil {
		return nil, err
	}
	return &status, nil
}

// Add stages paths relative to the repository directory. Use "." to stage all changes.
func (g *Git) Add(ctx context.Context, path string, files []string) error {
	folder, err := checkedPath(path)
	if err != nil {
		return err
	}
	if len(files) == 0 {
		return errors.New("specify at least one file to stage")
	}
	for _, file := range files {
		if file == "" || len(file) > 4096 || !utf8.ValidString(file) || strings.ContainsAny(file, "\x00\r\n") ||
			strings.HasPrefix(file, "/") || strings.HasPrefix(file, ":") || strings.Contains("/"+file+"/", "/../") {
			return errors.New("Git files must be relative paths within the repository")
		}
	}
	return g.sandbox.fileAPI(ctx, "POST", "/git/add", nil, map[string]any{"path": folder, "files": files}, nil)
}

type GitCommitOptions struct {
	Author     string
	Email      string
	AllowEmpty bool
}

type GitCommitResult struct {
	Hash string `json:"hash"`
}

type GitCommit struct {
	Hash      string `json:"hash"`
	Author    string `json:"author"`
	Email     string `json:"email"`
	Timestamp string `json:"timestamp"` // ISO 8601 author date.
	Message   string `json:"message"`   // Commit subject.
}

func fullGitHash(hash string) bool {
	return (len(hash) == 40 || len(hash) == 64) && gitCommitID.MatchString(hash)
}

// Commit records staged changes. Both Author and Email are required.
func (g *Git) Commit(ctx context.Context, path, message string, opts *GitCommitOptions) (*GitCommitResult, error) {
	folder, err := checkedPath(path)
	if err != nil {
		return nil, err
	}
	validIdentity := func(value string) bool {
		return strings.TrimSpace(value) != "" && utf8.ValidString(value) && !strings.ContainsAny(value, "\x00\r\n<>")
	}
	if opts == nil || !validIdentity(opts.Author) || !validIdentity(opts.Email) {
		return nil, errors.New("provide a Git author name and email")
	}
	if strings.TrimSpace(message) == "" || !utf8.ValidString(message) || strings.ContainsRune(message, 0) {
		return nil, errors.New("provide a valid Git commit message")
	}
	body := map[string]any{
		"path": folder, "message": message, "author": opts.Author, "email": opts.Email, "allow_empty": opts.AllowEmpty,
	}
	var result GitCommitResult
	if err = g.sandbox.fileAPI(ctx, "POST", "/git/commit", nil, body, &result); err != nil {
		return nil, err
	}
	if !fullGitHash(result.Hash) {
		return nil, errors.New("invalid commit hash in Git response, check history before retrying")
	}
	return &result, nil
}

// History returns commits reachable from HEAD in git log order.
func (g *Git) History(ctx context.Context, path string) ([]GitCommit, error) {
	q, err := filePathQuery(path)
	if err != nil {
		return nil, err
	}
	// A missing field is a protocol error. An empty subject is valid Git history.
	var entries []struct {
		Hash                              string
		Author, Email, Timestamp, Message *string
	}
	if err = g.sandbox.fileAPI(ctx, "GET", "/git/history", q, nil, &entries); err != nil {
		return nil, err
	}
	if entries == nil {
		return nil, errors.New("expected a Git history array")
	}
	commits := make([]GitCommit, len(entries))
	for i, entry := range entries {
		if !fullGitHash(entry.Hash) || entry.Author == nil || entry.Email == nil || entry.Timestamp == nil || entry.Message == nil {
			return nil, errors.New("invalid entry in Git history")
		}
		commits[i] = GitCommit{
			Hash: entry.Hash, Author: *entry.Author, Email: *entry.Email,
			Timestamp: *entry.Timestamp, Message: *entry.Message,
		}
	}
	return commits, nil
}
