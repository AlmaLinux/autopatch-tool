# AlmaLinux Autopatch Agent

This is an isolated container environment for automatic autopatch failure recovery.

## Working Directory

- `/workspace/` -- root of all operations
- `/workspace/error_context.json` -- error details (type, traceback, package, branch)
- `/workspace/autopatch/{package}/` -- cloned autopatch config repo (mounted from host)
- `/workspace/rpms/{package}/` -- cloned RPM dist-git repo (mounted from host)
- `/workspace/result/` -- output directory (mounted from host)

## Invocation

- Automated: `claude --agent autopatch-fixer -p "..."` -- all instructions are in the agent definition
- Manual: use the `/fix-autopatch` command

## Environment Variables

- `PACKAGE` -- package name (e.g. `httpd`)
- `BRANCH` -- rpms branch from webhook (e.g. `c9-beta`) — upstream spec file is here
- `CONFIG_BRANCH` -- resolved autopatch config branch (e.g. `a9`) — config.yaml is here
- `DRY_RUN` -- if `"true"`, analyze only, do not commit changes
- `REFERENCE_BRANCH` -- (optional) stream branch name (e.g. `a10s`) that may already have a fix

## Reference Branch

When processing any branch, the orchestrator looks for a sibling branch that may
already have a fix (e.g. a10→a10s, a10-beta→a10s or a10, a10s→a10).
If found, it mounts it read-only at:

    /workspace/autopatch_ref/{package}/

The agent should compare the reference config with the current config FIRST,
since sibling branches often already have the same fix applied.

## Important: No Git/Network Operations

This container has NO credentials and NO network access to Gitea.
Your job is ONLY to:
1. Analyze the error and fix `config.yaml`
2. Validate the fix
3. Write the result to `/workspace/result/agent_result.json`

The host system handles all git push and PR creation after the container exits.
When the config has nothing left to patch, the result is a deprecation proposal
(`"deprecate": true` with a `confidence`) instead: the host opens no PR. It
renames the config branch to `<branch>-deprecated` itself when the confidence
is high enough, and otherwise posts the proposed rename to Slack.

## Authentication

Claude Code uses OAuth (session persisted via a mounted volume).
No API key is needed.
