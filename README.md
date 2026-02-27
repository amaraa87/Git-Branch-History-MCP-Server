# 🌿 Git Branch History MCP Server

An MCP (Model Context Protocol) server that manages Claude conversation history **per Git branch**. When you switch branches, Claude automatically loads the relevant context. When history gets too long, it compacts and summarizes.

## Features

- **🔀 Branch-aware history** — Each Git branch has its own conversation context
- **🔍 Auto-detect branch** — Detects current branch via `git branch --show-current`
- **📦 Auto-compact** — Warns when approaching token limits, supports compaction with snapshot backup
- **🐳 Docker Desktop MCP** — Runs as a Docker container in Docker Desktop's MCP Toolkit
- **💾 Persistent storage** — SQLite database persisted via Docker volume
- **📸 Snapshots** — Old history saved before compaction for reference

## Tools

| Tool | Description |
|------|-------------|
| `git_history_get_branch` | Detect current branch and check if history exists |
| `git_history_save` | Save/append conversation context to current branch |
| `git_history_load` | Load conversation history for current/specified branch |
| `git_history_compact` | Replace history with a summary (saves snapshot of old) |
| `git_history_list_branches` | List all branches with saved history and stats |
| `git_history_delete` | Delete a branch's history permanently |
| `git_history_check_switch` | Detect branch switches and auto-load new context |

## Setup with Docker Desktop

### 1. Build the Docker Image

```bash
cd git-branch-history-mcp
docker build -t git-branch-history-mcp .
```

### 2. Create a Persistent Volume

```bash
docker volume create git-branch-history-data
```

### 3. Configure in Docker Desktop MCP

In Docker Desktop → Settings → MCP Toolkit, add this server config:

```json
{
  "mcpServers": {
    "git-branch-history": {
      "command": "docker",
      "args": [
        "run", "-i", "--rm",
        "-v", "/path/to/your/repos:/repos:ro",
        "-v", "git-branch-history-data:/data",
        "git-branch-history-mcp"
      ]
    }
  }
}
```

**Important:** Replace `/path/to/your/repos` with the parent directory of your Git repos.

### For Windows (Docker Desktop):
```json
{
  "mcpServers": {
    "git-branch-history": {
      "command": "docker",
      "args": [
        "run", "-i", "--rm",
        "-v", "C:\\Users\\YourName\\projects:/repos:ro",
        "-v", "git-branch-history-data:/data",
        "git-branch-history-mcp"
      ]
    }
  }
}
```

### For Claude Code (`~/.claude/claude_desktop_config.json`):
```json
{
  "mcpServers": {
    "git-branch-history": {
      "command": "docker",
      "args": [
        "run", "-i", "--rm",
        "-v", "/Users/yourname/projects:/repos:ro",
        "-v", "git-branch-history-data:/data",
        "git-branch-history-mcp"
      ]
    }
  }
}
```

## Usage Workflow

### 1. Start working on a branch
```
You: "I'm working on /repos/my-ecommerce-project, load my branch context"
Claude: [calls git_history_check_switch] → Detects branch `feature/gift-wrapping`
        [calls git_history_load] → Loads previous context for this branch
```

### 2. Save progress during conversation
```
You: "Save our conversation progress"
Claude: [calls git_history_save] → Saves summary of what was discussed/decided
        → Reports: "Saved. Token usage: 45% (45,000 / 100,000)"
```

### 3. Switch branches
```
You: "I switched to the payment-fix branch, load that context"
Claude: [calls git_history_check_switch] → Detects switch to `fix/payment-ux`
        [calls git_history_load] → Loads payment branch context
        "Loading context for fix/payment-ux. Last session: you were fixing the credit card form validation..."
```

### 4. Compact when approaching limits
```
Claude: "⚠️ History is at 78% of token limit. Want me to compact?"
You: "Yes, compact it"
Claude: [summarizes the full history into key points]
        [calls git_history_compact] → Replaces with summary, saves snapshot
        "Compacted! Went from 78,000 to 12,000 tokens (85% savings)"
```

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `HISTORY_DB_DIR` | `/data` | Directory for SQLite database |
| `MAX_TOKENS` | `100000` | Maximum token estimate before warning |
| `COMPACT_THRESHOLD` | `0.75` | Percentage of max before warning (0.0-1.0) |

## Architecture

```
┌─────────────────────────┐
│    Claude / Claude Code   │
│         (Client)          │
└──────────┬────────────────┘
           │ stdio (MCP Protocol)
           ▼
┌─────────────────────────┐
│  Git Branch History MCP  │
│    (Docker Container)    │
│                          │
│  ┌────────────────────┐  │
│  │   FastMCP Server   │  │
│  └────────┬───────────┘  │
│           │              │
│  ┌────────▼───────────┐  │
│  │   SQLite Database  │  │
│  │  /data/branch_     │  │
│  │   history.db       │  │
│  └────────────────────┘  │
│           │              │
│  ┌────────▼───────────┐  │
│  │   Git CLI          │  │
│  │  (branch detect)   │  │
│  └────────────────────┘  │
└─────────────────────────┘
     │              │
     ▼              ▼
  /repos (ro)    /data (rw)
  (your code)   (persistent)
```

## Database Schema

- **projects** — Tracks repositories by path
- **branch_histories** — One row per branch per project, stores history text
- **history_snapshots** — Backup of old history before compaction

## Tips

- Always mount your repos directory as **read-only** (`:ro`) for safety
- The `/data` volume persists across container restarts
- Use `git_history_list_branches` to see all tracked branches and their token usage
- Compact early and often — don't wait until you hit the limit
- The server auto-creates entries for new branches on first access
