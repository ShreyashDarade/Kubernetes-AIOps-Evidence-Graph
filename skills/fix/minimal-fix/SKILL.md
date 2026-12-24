---
name: minimal-fix
description: Make the smallest correct change that removes the root cause. Use for every code fix.
---
# Steps

1. Open the file named in the diagnosis and confirm the diagnosis against the code.
2. Fix the cause where it arises. Do not hide it with a broad `except`, a retry or a default that masks bad data.
3. Follow the behaviour the documentation describes.
4. Match the style around you: names, types, error handling, comments.
5. Fix the same mistake elsewhere only when it is plainly the same bug.
6. Read the edited file again from top to bottom before you finish.

# Do not

- Rename, reformat or refactor anything unrelated.
- Change public response shapes, status codes or schemas beyond what the bug requires.
- Add dependencies, or edit build, deployment or lock files.
- Special-case the probe's input. The fix must hold for every input of that kind.
- Add tests, debug output or explanatory comments about this incident.
