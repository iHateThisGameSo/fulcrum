# Project Agent Rules (`AGENTS.md`)

Extends `~/AGENTS.md` for this repository.

## Project Context

- **Purpose:** <one-line description of what this repository does>
- **Primary language / stack:** <e.g., Python 3.12, TypeScript, Go>
- **Test command:** `<e.g., pytest -q>`
- **Lint / typecheck command:** `<e.g., ruff check .>`

## Repository-Specific Rules

- Work in an isolated branch or worktree when collaborating with other agents.
- Acquire `fulcrum lock` before mutating shared files, migrations, or release state.
- Update the active `fulcrum handoff` before switching models or ending a session.
