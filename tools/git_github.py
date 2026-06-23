"""Git branch / commit / push and GitHub PR creation via gh CLI."""

import subprocess
from pathlib import Path
from typing import Any


def _run(cmd: list[str], cwd: str) -> tuple[int, str, str]:
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def create_upgrade_pr(
    terraform_dir: str,
    branch_name: str,
    commit_message: str,
    pr_title: str,
    pr_body: str,
) -> dict[str, Any]:
    """
    1. Create a new git branch
    2. Stage all modified tracked files
    3. Commit
    4. Push to origin
    5. Open a GitHub PR via `gh pr create`
    """
    cwd = str(Path(terraform_dir).resolve())

    # Confirm this is a git repo
    rc, _, err = _run(["git", "rev-parse", "--git-dir"], cwd)
    if rc != 0:
        return {
            "error": "Not a git repository",
            "detail": err,
            "hint": "Run `git init` and add an origin remote first.",
        }

    # Remember the base branch so the PR targets it
    _, base_branch, _ = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd)
    base_branch = base_branch or "main"

    # Create (or switch to) the upgrade branch
    rc, _, err = _run(["git", "checkout", "-b", branch_name], cwd)
    if rc != 0:
        rc2, _, err2 = _run(["git", "checkout", branch_name], cwd)
        if rc2 != 0:
            return {"error": f"Cannot create branch '{branch_name}'", "detail": err}

    # Stage every modified tracked file (covers .tf and .tfvars)
    _run(["git", "add", "-u"], cwd)

    # Also stage any new untracked .tf/.tfvars files that were created
    _run(["git", "add", "*.tf", "**/*.tf", "*.tfvars", "**/*.tfvars"], cwd)

    # Bail if nothing staged
    rc, status, _ = _run(["git", "status", "--porcelain"], cwd)
    if not status:
        return {
            "error": "Nothing to commit — no changes detected in Terraform files.",
            "hint": "Verify that update_terraform_file succeeded and saved the files.",
        }

    # Commit
    rc, _, err = _run(["git", "commit", "-m", commit_message], cwd)
    if rc != 0:
        return {"error": "Commit failed", "detail": err}

    # Push
    rc, _, err = _run(["git", "push", "-u", "origin", branch_name], cwd)
    if rc != 0:
        return {
            "warning": "Committed locally but push failed.",
            "detail": err,
            "hint": f"Run: git push -u origin {branch_name}",
            "branch": branch_name,
        }

    # Open PR
    rc, pr_url, err = _run(
        [
            "gh", "pr", "create",
            "--title", pr_title,
            "--body", pr_body,
            "--head", branch_name,
            "--base", base_branch,
        ],
        cwd,
    )
    if rc != 0:
        return {
            "warning": "Branch pushed but PR creation failed.",
            "detail": err,
            "branch": branch_name,
            "hint": "Install the gh CLI (`gh auth login`) or create the PR manually.",
        }

    return {
        "success": True,
        "pr_url": pr_url,
        "branch": branch_name,
        "base_branch": base_branch,
    }
