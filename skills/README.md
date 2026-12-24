# Skills

Skills teach the lifecycle's agents how to do something. To add a capability, add a folder with a
`SKILL.md`. No Python change is needed. Restart the service to load it.

| Folder | Used by |
| --- | --- |
| `shared/` | Every agent |
| `diagnose/` | The agent that finds the root cause and writes the probe |
| `fix/` | The agent that edits the code |
| `review/` | The agent that approves or rejects the change. Every skill here is a check that must pass |

```markdown
---
name: node-stack-trace
description: Read Node.js stack traces. Use when the logs contain "at Object.<anonymous>" frames.
---
# Steps
1. ...
```

- `name` must match the folder name: lowercase letters, digits and hyphens.
- `description` says when to use the skill. An agent sees only this line until it opens the file.
- The service refuses to start if a skill is invalid.

A skill adds knowledge. It cannot give an agent new permissions, and a new log source, code host,
builder or deploy target still needs an adapter in `src/lifecycle/providers/`.
