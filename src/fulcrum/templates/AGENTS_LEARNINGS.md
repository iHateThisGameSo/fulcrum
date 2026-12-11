# AGENTS_LEARNINGS.md: Shared Technical Pitfalls

Read by all agent runtimes after `~/AGENTS.md`. Store only live, recurring technical traps that save time across providers.

## Contract

- Maximum 15 live entries. Remove an entry once it is automated, fixed upstream, or no longer relevant.
- Acquire a scope lock (`fulcrum lock exec ~/AGENTS_LEARNINGS.md --reason "update learnings" -- ...`) before editing.
- Format: `- **Topic:** symptom -> what to do / avoid.`

## Active Pitfalls

- **Piped exit codes:** `cmd | tail -n 1 && next` hides a failure in `cmd` -> run critical commands without pipes or enable `set -o pipefail`.
- **Claude Code and `CLAUDE.md`:** a stray `CLAUDE.md` in a directory or ancestor can shadow `AGENTS.md` -> avoid creating `CLAUDE.md` and run `fulcrum doctor` to detect conflicts.
- **Git env leaks in tests:** hooks and subprocess tests can inherit `GIT_DIR` or `GIT_WORK_TREE` and mutate the parent repo -> strip `GIT_*` variables inside Git test fixtures.
