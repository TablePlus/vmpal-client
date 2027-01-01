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

func gitSource(repo string) (string, error) {
	if strings.TrimSpace(repo) == "" || len(repo) > 4096 || !utf8.ValidString(repo) || strings.ContainsAny(repo, "\x00\r\n") || strings.HasPrefix(repo, "-") {
		return "", errors.New("invalid Git source")
	}
	if !strings.Contains(repo, ":") {
		return checkedPath(repo)
	} else if strings.Contains(repo, "://") {
		u, err := url.Parse(repo)
		if err != nil || (u.User != nil && (u.Scheme == "https" || u.Scheme == "http")) {
			return "", errors.New("provide a Git URL without embedded HTTP credentials")
		}
	}
	return repo, nil
}

func validateGitFiles(files []string) error {
	if len(files) == 0 {
		return errors.New("specify at least one repository-relative file")
	}
	for _, file := range files {
		if file == "" || len(file) > 4096 || !utf8.ValidString(file) || strings.ContainsAny(file, "\x00\r\n") ||
			strings.HasPrefix(file, "/") || strings.HasPrefix(file, ":") || strings.Contains("/"+file+"/", "/../") {
			return errors.New("Git files must be relative paths within the repository")
		}
	}
	return nil
}

// Clone accepts a git remote or an existing repository path in the same sandbox.
// Select either a branch or a commit. A zero depth uses Git's default.
func (g *Git) Clone(ctx context.Context, repo, path string, opts *GitCloneOptions) error {
	destination, err := checkedPath(path)
	if err != nil {
		return err
	}
	repo, err = gitSource(repo)
	if err != nil {
		return err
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
	if err := validateGitFiles(files); err != nil {
		return err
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

type GitRemote struct {
	Name string
	URL  string
}

type GitDeleteBranchOptions struct{ Force bool }
type GitPullOptions struct {
	Remote, Branch string
	// Pass credentials only to trusted repositories in trusted sandboxes.
	Username, Password string
}
type GitPushOptions struct {
	Remote, Branch     string
	Username, Password string
	SetUpstream        bool
}
type GitResetOptions struct {
	Mode   string // mixed (default), soft, hard, merge or keep
	Target string
	Files  []string // Repository-relative paths. Nil selects the whole repository.
}
type GitRestoreOptions struct {
	Source           string
	Staged, Worktree bool
}
type GitConfigOptions struct {
	Scope string // Defaults to global, or local when Path is provided.
	Path  string
}

func validGitRef(name string) bool {
	return strings.TrimSpace(name) != "" && len(name) <= 4096 && utf8.ValidString(name) && !strings.HasPrefix(name, "-") && !strings.ContainsAny(name, "\x00\r\n")
}

func (g *Git) change(ctx context.Context, method, route, path string, body map[string]any) error {
	folder, err := checkedPath(path)
	if err != nil {
		return err
	}
	body["path"] = folder
	return g.sandbox.fileAPI(ctx, method, "/git/"+route, nil, body, nil)
}

func (g *Git) ListBranches(ctx context.Context, path string) ([]string, error) {
	q, err := filePathQuery(path)
	if err != nil {
		return nil, err
	}
	var result struct{ Branches []string }
	if err := g.sandbox.fileAPI(ctx, "GET", "/git/branches", q, nil, &result); err != nil {
		return nil, err
	}
	if result.Branches == nil {
		return nil, errors.New("invalid Git branch list")
	}
	for _, name := range result.Branches {
		if name == "" {
			return nil, errors.New("invalid Git branch name")
		}
	}
	return result.Branches, nil
}

// CreateBranch creates a local branch at HEAD without switching to it.
func (g *Git) CreateBranch(ctx context.Context, path, name string) error {
	if !validGitRef(name) {
		return errors.New("invalid Git branch")
	}
	return g.change(ctx, "POST", "branches", path, map[string]any{"name": name})
}

func (g *Git) DeleteBranch(ctx context.Context, path, name string, opts *GitDeleteBranchOptions) error {
	if !validGitRef(name) {
		return errors.New("invalid Git branch")
	}
	return g.change(ctx, "DELETE", "branches", path, map[string]any{"name": name, "force": opts != nil && opts.Force})
}

func (g *Git) CheckoutBranch(ctx context.Context, path, name string) error {
	if !validGitRef(name) {
		return errors.New("invalid Git branch")
	}
	return g.change(ctx, "POST", "checkout", path, map[string]any{"branch": name})
}

func (g *Git) ListRemotes(ctx context.Context, path string) ([]GitRemote, error) {
	q, err := filePathQuery(path)
	if err != nil {
		return nil, err
	}
	var result struct{ Remotes []GitRemote }
	if err := g.sandbox.fileAPI(ctx, "GET", "/git/remotes", q, nil, &result); err != nil {
		return nil, err
	}
	if result.Remotes == nil {
		return nil, errors.New("invalid Git remote list")
	}
	for _, remote := range result.Remotes {
		if remote.Name == "" {
			return nil, errors.New("invalid Git remote name")
		}
	}
	return result.Remotes, nil
}

func (g *Git) AddRemote(ctx context.Context, path, name, repo string) error {
	if !validGitRef(name) {
		return errors.New("invalid Git remote")
	}
	repo, err := gitSource(repo)
	if err != nil {
		return err
	}
	return g.change(ctx, "POST", "remotes", path, map[string]any{"name": name, "url": repo})
}

func gitTransfer(remote, branch, username, password string) (map[string]any, error) {
	body := map[string]any{}
	if remote != "" {
		if !validGitRef(remote) || strings.Contains(remote, ":") {
			return nil, errors.New("use a Git remote name")
		}
		body["remote"] = remote
	}
	if branch != "" {
		if !validGitRef(branch) {
			return nil, errors.New("invalid Git branch")
		}
		body["branch"] = branch
	}
	for key, value := range map[string]string{"username": username, "password": password} {
		if value != "" {
			if len(value) > 4096 || strings.ContainsAny(value, "\r\n\x00") || !utf8.ValidString(value) {
				return nil, errors.New("invalid Git credentials")
			}
			body[key] = value
		}
	}
	return body, nil
}

// Pull fast-forwards the current branch.
func (g *Git) Pull(ctx context.Context, path string, opts *GitPullOptions) error {
	if opts == nil {
		opts = &GitPullOptions{}
	}
	body, err := gitTransfer(opts.Remote, opts.Branch, opts.Username, opts.Password)
	if err != nil {
		return err
	}
	return g.change(ctx, "POST", "pull", path, body)
}

// Push defaults to the current branch and origin.
func (g *Git) Push(ctx context.Context, path string, opts *GitPushOptions) error {
	if opts == nil {
		opts = &GitPushOptions{}
	}
	body, err := gitTransfer(opts.Remote, opts.Branch, opts.Username, opts.Password)
	if err != nil {
		return err
	}
	body["setUpstream"] = opts.SetUpstream
	return g.change(ctx, "POST", "push", path, body)
}

// Reset unstages files or resets to a revision. Hard reset discards tracked changes.
func (g *Git) Reset(ctx context.Context, path string, opts *GitResetOptions) error {
	if opts == nil {
		opts = &GitResetOptions{}
	}
	mode := opts.Mode
	switch mode {
	case "":
		mode = "mixed"
	case "mixed", "soft", "hard", "merge", "keep":
	default:
		return errors.New("use mixed, soft, hard, merge or keep")
	}
	body := map[string]any{"mode": mode}
	if opts.Files != nil {
		if mode != "mixed" {
			return errors.New("only mixed reset accepts files")
		}
		if err := validateGitFiles(opts.Files); err != nil {
			return err
		}
		body["files"] = opts.Files
	}
	if opts.Target != "" {
		if !validGitRef(opts.Target) {
			return errors.New("invalid Git reset target")
		}
		body["target"] = opts.Target
	}
	return g.change(ctx, "POST", "reset", path, body)
}

// Restore defaults to restoring the specified files in the working tree.
func (g *Git) Restore(ctx context.Context, path string, files []string, opts *GitRestoreOptions) error {
	if err := validateGitFiles(files); err != nil {
		return err
	}
	if opts == nil {
		opts = &GitRestoreOptions{}
	}
	body := map[string]any{"files": files, "staged": opts.Staged, "worktree": opts.Worktree}
	if opts.Source != "" {
		if !validGitRef(opts.Source) {
			return errors.New("invalid Git restore source")
		}
		body["source"] = opts.Source
	}
	return g.change(ctx, "POST", "restore", path, body)
}

var gitConfigKey = regexp.MustCompile("^[A-Za-z0-9][A-Za-z0-9-]*(\\..+)?\\.[A-Za-z][A-Za-z0-9-]*$")

func gitSetting(key string, opts *GitConfigOptions) (map[string]string, error) {
	if !gitConfigKey.MatchString(key) || !utf8.ValidString(key) || strings.ContainsAny(key, "\x00\r\n") {
		return nil, errors.New("invalid Git configuration key")
	}
	if opts == nil {
		opts = &GitConfigOptions{}
	}
	if opts.Path != "" && (opts.Scope == "" || opts.Scope == "local") {
		path, err := checkedPath(opts.Path)
		if err != nil {
			return nil, err
		}
		return map[string]string{"key": key, "scope": "local", "path": path}, nil
	}
	if opts.Path == "" && (opts.Scope == "" || opts.Scope == "global") {
		return map[string]string{"key": key, "scope": "global"}, nil
	}
	return nil, errors.New("use a repository path for local Git settings only")
}

// GetConfig returns nil when unset, or a pointer to a possibly empty string.
func (g *Git) GetConfig(ctx context.Context, key string, opts *GitConfigOptions) (*string, error) {
	params, err := gitSetting(key, opts)
	if err != nil {
		return nil, err
	}
	q := url.Values{}
	for k, v := range params {
		q.Set(k, v)
	}
	var result map[string]*string
	if err := g.sandbox.fileAPI(ctx, "GET", "/git/config", q, nil, &result); err != nil {
		return nil, err
	}
	value, ok := result["value"]
	if !ok {
		return nil, errors.New("missing Git configuration value")
	}
	return value, nil
}

// SetConfig writes a sandbox-wide setting by default. Supply Path for repository-local settings.
func (g *Git) SetConfig(ctx context.Context, key, value string, opts *GitConfigOptions) error {
	body, err := gitSetting(key, opts)
	if err != nil {
		return err
	}
	if !utf8.ValidString(value) || strings.ContainsRune(value, 0) {
		return errors.New("invalid Git configuration value")
	}
	body["value"] = value
	return g.sandbox.fileAPI(ctx, "POST", "/git/config", nil, body, nil)
}
