// Use a VMPal client key and URL in the calling program's environment.
// Local: VMPAL_V1_API_URL=http://127.0.0.1:39868 (or the URL in Settings)
// Fleet: VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox
// Set VMPAL_API_KEY to the matching key from Add Client.
// The repository lives only in the disposable sandbox. No remote is used.

package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"strings"

	vmpal "github.com/TablePlus/vmpal-client/Go"
)

func main() {
	if err := run(context.Background()); err != nil {
		log.Fatal(err)
	}
}

func run(ctx context.Context) (err error) {
	var client vmpal.Client
	box, err := client.Create(ctx, "node:24", nil)
	if err != nil {
		return err
	}
	defer func() { err = errors.Join(err, box.Delete(context.Background())) }()

	if err := box.UpdateEnv(ctx, map[string]string{"STAGE": "test"}, nil); err != nil {
		return err
	}
	result, err := box.Exec(ctx, []string{"printenv", "STAGE"}, &vmpal.ExecOptions{Check: true})
	if err != nil {
		return err
	}
	if err := box.UpdateEnv(ctx, nil, []string{"STAGE"}); err != nil {
		return err
	}

	git := box.Git()
	if err := git.Init(ctx, "repo"); err != nil {
		return err
	}
	data := []byte("Stage: " + strings.TrimSpace(result.Stdout) + "\n")
	if err := box.WriteFile(ctx, "repo/README.md", data); err != nil {
		return err
	}
	if err := git.Add(ctx, "repo", []string{"README.md"}); err != nil {
		return err
	}
	commit, err := git.Commit(ctx, "repo", "Record the stage", &vmpal.GitCommitOptions{
		Author: "Sam", Email: "sam@example.com",
	})
	if err != nil {
		return err
	}
	history, err := git.History(ctx, "repo")
	if err != nil {
		return err
	}
	if len(history) == 0 || history[0].Hash != commit.Hash {
		return errors.New("the new commit is missing from history")
	}
	fmt.Println(history[0].Hash, history[0].Message)
	return nil
}
