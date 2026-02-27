"""
Git Branch History MCP Server

An MCP server that manages Claude conversation history per Git branch.
- Saves/loads conversation context per branch
- Auto-detects branch switches
- Compacts history when approaching token limits
- Works with Docker Desktop MCP Toolkit
"""

import json
import os
import sqlite3
import subprocess
import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, List, Dict, Any
from contextlib import asynccontextmanager

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field, ConfigDict

# ─── Configuration ───────────────────────────────────────────────────────────

DB_DIR = os.environ.get("HISTORY_DB_DIR", "/data")
DB_PATH = os.path.join(DB_DIR, "branch_history.db")
MAX_TOKENS_ESTIMATE = int(os.environ.get("MAX_TOKENS", "100000"))
COMPACT_THRESHOLD = float(os.environ.get("COMPACT_THRESHOLD", "0.75"))  # 75% of max
CHARS_PER_TOKEN = 4  # rough estimate

# Host-to-container path mapping for Docker Desktop MCP
# When running in Docker, host paths like /Users/name/projects are mounted at /host/projects
HOST_MOUNT_PREFIX = os.environ.get("HOST_MOUNT_PREFIX", "")  # e.g., "/Users/amarsanaajagal"
CONTAINER_MOUNT_POINT = os.environ.get("CONTAINER_MOUNT_POINT", "/host")

# ─── Database Setup ──────────────────────────────────────────────────────────

def get_db() -> sqlite3.Connection:
    """Get database connection with WAL mode for better concurrency."""
    os.makedirs(DB_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    """Initialize the database schema."""
    conn = get_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            repo_path TEXT NOT NULL UNIQUE,
            name TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS branch_histories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            branch_name TEXT NOT NULL,
            history_text TEXT NOT NULL DEFAULT '',
            token_estimate INTEGER NOT NULL DEFAULT 0,
            compacted_count INTEGER NOT NULL DEFAULT 0,
            last_updated TEXT NOT NULL DEFAULT (datetime('now')),
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            FOREIGN KEY (project_id) REFERENCES projects(id),
            UNIQUE(project_id, branch_name)
        );

        CREATE TABLE IF NOT EXISTS history_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            branch_history_id INTEGER NOT NULL,
            snapshot_text TEXT NOT NULL,
            token_estimate INTEGER NOT NULL,
            reason TEXT NOT NULL DEFAULT 'compact',
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            FOREIGN KEY (branch_history_id) REFERENCES branch_histories(id)
        );

        CREATE INDEX IF NOT EXISTS idx_branch_histories_project_branch
            ON branch_histories(project_id, branch_name);

        CREATE INDEX IF NOT EXISTS idx_snapshots_branch_history
            ON history_snapshots(branch_history_id);
    """)
    conn.commit()
    conn.close()


# ─── Helpers ─────────────────────────────────────────────────────────────────

def estimate_tokens(text: str) -> int:
    """Rough token estimate based on character count."""
    return len(text) // CHARS_PER_TOKEN


def to_container_path(host_path: str) -> str:
    """Map a host filesystem path to the container mount path."""
    if HOST_MOUNT_PREFIX and host_path.startswith(HOST_MOUNT_PREFIX):
        return CONTAINER_MOUNT_POINT + host_path[len(HOST_MOUNT_PREFIX):]
    # If path already starts with container mount point, or no mapping configured
    if os.path.exists(host_path):
        return host_path
    # Try under the container mount point as a fallback
    candidate = CONTAINER_MOUNT_POINT + host_path
    if os.path.exists(candidate):
        return candidate
    return host_path


def get_current_branch(repo_path: str) -> Optional[str]:
    """Get the current Git branch for a repo path."""
    container_path = to_container_path(repo_path)
    try:
        result = subprocess.run(
            ["git", "-C", container_path, "branch", "--show-current"],
            capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass
    return None


def get_repo_name(repo_path: str) -> str:
    """Extract repo name from path."""
    return Path(repo_path).name


def get_or_create_project(conn: sqlite3.Connection, repo_path: str) -> int:
    """Get or create a project entry, returns project_id."""
    row = conn.execute(
        "SELECT id FROM projects WHERE repo_path = ?", (repo_path,)
    ).fetchone()
    if row:
        return row["id"]
    cursor = conn.execute(
        "INSERT INTO projects (repo_path, name) VALUES (?, ?)",
        (repo_path, get_repo_name(repo_path))
    )
    conn.commit()
    return cursor.lastrowid


def get_or_create_branch_history(
    conn: sqlite3.Connection, project_id: int, branch_name: str
) -> Dict[str, Any]:
    """Get or create a branch history entry."""
    row = conn.execute(
        "SELECT * FROM branch_histories WHERE project_id = ? AND branch_name = ?",
        (project_id, branch_name)
    ).fetchone()
    if row:
        return dict(row)
    conn.execute(
        "INSERT INTO branch_histories (project_id, branch_name) VALUES (?, ?)",
        (project_id, branch_name)
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM branch_histories WHERE project_id = ? AND branch_name = ?",
        (project_id, branch_name)
    ).fetchone()
    return dict(row)


# ─── MCP Server ──────────────────────────────────────────────────────────────

@asynccontextmanager
async def app_lifespan(app):
    """Initialize database on startup."""
    init_db()
    yield {}

mcp = FastMCP("git_branch_history_mcp", lifespan=app_lifespan)


# ─── Input Models ────────────────────────────────────────────────────────────

class RepoInput(BaseModel):
    """Base input with repo path."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    repo_path: str = Field(
        ...,
        description="Absolute path to the Git repository (e.g., '/workspace/my-project')",
        min_length=1
    )


class SaveHistoryInput(BaseModel):
    """Input for saving conversation history to a branch."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    repo_path: str = Field(
        ..., description="Absolute path to the Git repository", min_length=1
    )
    branch_name: Optional[str] = Field(
        default=None,
        description="Branch name. If not provided, auto-detects current branch."
    )
    history: str = Field(
        ...,
        description="The conversation history/context to save",
        min_length=1
    )
    append: bool = Field(
        default=True,
        description="If True, append to existing history. If False, replace it."
    )


class LoadHistoryInput(BaseModel):
    """Input for loading conversation history for a branch."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    repo_path: str = Field(
        ..., description="Absolute path to the Git repository", min_length=1
    )
    branch_name: Optional[str] = Field(
        default=None,
        description="Branch name. If not provided, auto-detects current branch."
    )


class CompactHistoryInput(BaseModel):
    """Input for compacting/summarizing branch history."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    repo_path: str = Field(
        ..., description="Absolute path to the Git repository", min_length=1
    )
    branch_name: Optional[str] = Field(
        default=None,
        description="Branch name. If not provided, auto-detects current branch."
    )
    summary: str = Field(
        ...,
        description="The compacted/summarized version of the history",
        min_length=1
    )


class ListBranchesInput(BaseModel):
    """Input for listing all tracked branches."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    repo_path: str = Field(
        ..., description="Absolute path to the Git repository", min_length=1
    )


class DeleteBranchHistoryInput(BaseModel):
    """Input for deleting a branch's history."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    repo_path: str = Field(
        ..., description="Absolute path to the Git repository", min_length=1
    )
    branch_name: str = Field(
        ..., description="Branch name to delete history for", min_length=1
    )


# ─── Tools ───────────────────────────────────────────────────────────────────

@mcp.tool(
    name="git_history_get_branch",
    annotations={
        "title": "Get Current Git Branch",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }
)
async def get_branch(params: RepoInput) -> str:
    """Detect the current Git branch for a repository.

    Returns the current branch name and whether history exists for it.

    Args:
        params (RepoInput): Repository path.

    Returns:
        str: JSON with branch name and history status.
    """
    branch = get_current_branch(params.repo_path)
    if not branch:
        return json.dumps({
            "error": f"Could not detect Git branch at '{params.repo_path}'. "
                     "Ensure the path is a valid Git repository."
        })

    conn = get_db()
    try:
        project_id = get_or_create_project(conn, params.repo_path)
        row = conn.execute(
            "SELECT token_estimate, last_updated, compacted_count "
            "FROM branch_histories WHERE project_id = ? AND branch_name = ?",
            (project_id, branch)
        ).fetchone()

        result = {
            "branch": branch,
            "repo": params.repo_path,
            "has_history": row is not None,
        }
        if row:
            result.update({
                "token_estimate": row["token_estimate"],
                "last_updated": row["last_updated"],
                "compacted_count": row["compacted_count"],
                "near_limit": row["token_estimate"] > MAX_TOKENS_ESTIMATE * COMPACT_THRESHOLD,
            })
        return json.dumps(result, indent=2)
    finally:
        conn.close()


@mcp.tool(
    name="git_history_save",
    annotations={
        "title": "Save Branch History",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    }
)
async def save_history(params: SaveHistoryInput) -> str:
    """Save conversation history for the current or specified Git branch.

    Appends or replaces history text and tracks token usage.
    Warns if approaching the token limit.

    Args:
        params (SaveHistoryInput): Repo path, optional branch, history text, append flag.

    Returns:
        str: JSON with save confirmation and token usage stats.
    """
    branch = params.branch_name or get_current_branch(params.repo_path)
    if not branch:
        return json.dumps({
            "error": "Could not detect branch. Provide branch_name or ensure repo path is valid."
        })

    conn = get_db()
    try:
        project_id = get_or_create_project(conn, params.repo_path)
        bh = get_or_create_branch_history(conn, project_id, branch)

        if params.append and bh["history_text"]:
            new_history = bh["history_text"] + "\n\n---\n\n" + params.history
        else:
            new_history = params.history

        token_est = estimate_tokens(new_history)
        now = datetime.now(timezone.utc).isoformat()

        conn.execute(
            """UPDATE branch_histories
               SET history_text = ?, token_estimate = ?, last_updated = ?
               WHERE id = ?""",
            (new_history, token_est, now, bh["id"])
        )
        conn.commit()

        near_limit = token_est > MAX_TOKENS_ESTIMATE * COMPACT_THRESHOLD
        result = {
            "status": "saved",
            "branch": branch,
            "token_estimate": token_est,
            "max_tokens": MAX_TOKENS_ESTIMATE,
            "usage_percent": round((token_est / MAX_TOKENS_ESTIMATE) * 100, 1),
            "near_limit": near_limit,
        }
        if near_limit:
            result["warning"] = (
                f"History is at {result['usage_percent']}% of token limit. "
                "Consider compacting with git_history_compact."
            )
        return json.dumps(result, indent=2)
    finally:
        conn.close()


@mcp.tool(
    name="git_history_load",
    annotations={
        "title": "Load Branch History",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }
)
async def load_history(params: LoadHistoryInput) -> str:
    """Load conversation history for the current or specified Git branch.

    Automatically detects the current branch if not specified.
    Returns the full history text and metadata.

    Args:
        params (LoadHistoryInput): Repo path and optional branch name.

    Returns:
        str: JSON with history text and metadata.
    """
    branch = params.branch_name or get_current_branch(params.repo_path)
    if not branch:
        return json.dumps({
            "error": "Could not detect branch. Provide branch_name or ensure repo path is valid."
        })

    conn = get_db()
    try:
        project_id = get_or_create_project(conn, params.repo_path)
        bh = get_or_create_branch_history(conn, project_id, branch)

        near_limit = bh["token_estimate"] > MAX_TOKENS_ESTIMATE * COMPACT_THRESHOLD
        result = {
            "branch": branch,
            "history": bh["history_text"],
            "token_estimate": bh["token_estimate"],
            "max_tokens": MAX_TOKENS_ESTIMATE,
            "usage_percent": round((bh["token_estimate"] / MAX_TOKENS_ESTIMATE) * 100, 1),
            "compacted_count": bh["compacted_count"],
            "last_updated": bh["last_updated"],
            "near_limit": near_limit,
        }
        if near_limit:
            result["warning"] = (
                "History is approaching token limit. "
                "Consider compacting with git_history_compact."
            )
        return json.dumps(result, indent=2)
    finally:
        conn.close()


@mcp.tool(
    name="git_history_compact",
    annotations={
        "title": "Compact Branch History",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    }
)
async def compact_history(params: CompactHistoryInput) -> str:
    """Replace current branch history with a compacted summary.

    Saves the old history as a snapshot for reference, then replaces
    it with the provided summary. Use this when approaching token limits.

    Args:
        params (CompactHistoryInput): Repo path, optional branch, summary text.

    Returns:
        str: JSON with compaction results and new token usage.
    """
    branch = params.branch_name or get_current_branch(params.repo_path)
    if not branch:
        return json.dumps({
            "error": "Could not detect branch. Provide branch_name or ensure repo path is valid."
        })

    conn = get_db()
    try:
        project_id = get_or_create_project(conn, params.repo_path)
        bh = get_or_create_branch_history(conn, project_id, branch)

        old_tokens = bh["token_estimate"]

        # Save snapshot of old history
        if bh["history_text"]:
            conn.execute(
                """INSERT INTO history_snapshots
                   (branch_history_id, snapshot_text, token_estimate, reason)
                   VALUES (?, ?, ?, 'compact')""",
                (bh["id"], bh["history_text"], old_tokens)
            )

        # Replace with compacted summary
        new_tokens = estimate_tokens(params.summary)
        now = datetime.now(timezone.utc).isoformat()

        conn.execute(
            """UPDATE branch_histories
               SET history_text = ?, token_estimate = ?,
                   compacted_count = compacted_count + 1, last_updated = ?
               WHERE id = ?""",
            (params.summary, new_tokens, now, bh["id"])
        )
        conn.commit()

        return json.dumps({
            "status": "compacted",
            "branch": branch,
            "old_token_estimate": old_tokens,
            "new_token_estimate": new_tokens,
            "tokens_saved": old_tokens - new_tokens,
            "savings_percent": round(
                ((old_tokens - new_tokens) / max(old_tokens, 1)) * 100, 1
            ),
            "compacted_count": bh["compacted_count"] + 1,
            "snapshot_saved": True,
        }, indent=2)
    finally:
        conn.close()


@mcp.tool(
    name="git_history_list_branches",
    annotations={
        "title": "List Tracked Branches",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }
)
async def list_branches(params: ListBranchesInput) -> str:
    """List all branches with saved history for a repository.

    Shows token usage and last update time for each branch.

    Args:
        params (ListBranchesInput): Repository path.

    Returns:
        str: JSON with list of tracked branches and their stats.
    """
    conn = get_db()
    try:
        project_id = get_or_create_project(conn, params.repo_path)
        current_branch = get_current_branch(params.repo_path)

        rows = conn.execute(
            """SELECT branch_name, token_estimate, compacted_count,
                      last_updated, created_at
               FROM branch_histories
               WHERE project_id = ?
               ORDER BY last_updated DESC""",
            (project_id,)
        ).fetchall()

        branches = []
        for row in rows:
            branches.append({
                "branch": row["branch_name"],
                "is_current": row["branch_name"] == current_branch,
                "token_estimate": row["token_estimate"],
                "usage_percent": round(
                    (row["token_estimate"] / MAX_TOKENS_ESTIMATE) * 100, 1
                ),
                "compacted_count": row["compacted_count"],
                "last_updated": row["last_updated"],
                "has_content": row["token_estimate"] > 0,
            })

        return json.dumps({
            "repo": params.repo_path,
            "current_branch": current_branch,
            "tracked_branches": len(branches),
            "branches": branches,
        }, indent=2)
    finally:
        conn.close()


@mcp.tool(
    name="git_history_delete",
    annotations={
        "title": "Delete Branch History",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": False,
    }
)
async def delete_branch_history(params: DeleteBranchHistoryInput) -> str:
    """Delete saved history for a specific branch.

    Also deletes associated snapshots. This action is irreversible.

    Args:
        params (DeleteBranchHistoryInput): Repo path and branch name.

    Returns:
        str: JSON confirmation of deletion.
    """
    conn = get_db()
    try:
        project_id = get_or_create_project(conn, params.repo_path)
        row = conn.execute(
            "SELECT id FROM branch_histories WHERE project_id = ? AND branch_name = ?",
            (project_id, params.branch_name)
        ).fetchone()

        if not row:
            return json.dumps({
                "status": "not_found",
                "message": f"No history found for branch '{params.branch_name}'"
            })

        conn.execute(
            "DELETE FROM history_snapshots WHERE branch_history_id = ?",
            (row["id"],)
        )
        conn.execute(
            "DELETE FROM branch_histories WHERE id = ?",
            (row["id"],)
        )
        conn.commit()

        return json.dumps({
            "status": "deleted",
            "branch": params.branch_name,
            "message": f"History and snapshots for '{params.branch_name}' deleted."
        })
    finally:
        conn.close()


@mcp.tool(
    name="git_history_check_switch",
    annotations={
        "title": "Check Branch Switch",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }
)
async def check_branch_switch(params: RepoInput) -> str:
    """Check if a branch switch has occurred and return the new branch's history.

    Compares the current Git branch against the last known branch.
    If switched, returns the history for the new branch.
    Useful for auto-loading context on branch change.

    Args:
        params (RepoInput): Repository path.

    Returns:
        str: JSON with switch detection result and new branch history if applicable.
    """
    current_branch = get_current_branch(params.repo_path)
    if not current_branch:
        return json.dumps({
            "error": "Could not detect Git branch."
        })

    conn = get_db()
    try:
        project_id = get_or_create_project(conn, params.repo_path)

        # Get the most recently updated branch (our "last known" branch)
        last_row = conn.execute(
            """SELECT branch_name FROM branch_histories
               WHERE project_id = ?
               ORDER BY last_updated DESC LIMIT 1""",
            (project_id,)
        ).fetchone()

        last_branch = last_row["branch_name"] if last_row else None
        switched = last_branch is not None and last_branch != current_branch

        result: Dict[str, Any] = {
            "current_branch": current_branch,
            "previous_branch": last_branch,
            "switched": switched,
        }

        if switched or last_branch is None:
            # Load current branch history
            bh = get_or_create_branch_history(conn, project_id, current_branch)
            result["history"] = bh["history_text"]
            result["token_estimate"] = bh["token_estimate"]
            result["has_history"] = bh["token_estimate"] > 0
            if bh["token_estimate"] > MAX_TOKENS_ESTIMATE * COMPACT_THRESHOLD:
                result["warning"] = "Branch history is near token limit. Consider compacting."

        return json.dumps(result, indent=2)
    finally:
        conn.close()


# ─── Entry Point ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    mcp.run()
