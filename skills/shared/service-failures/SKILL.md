---
name: service-failures
description: Tell code bugs apart from configuration, dependency and infrastructure failures. Use at the start of every incident.
---
# Classify before acting

| Evidence | Likely cause | Fix in code? |
| --- | --- | --- |
| Exception raised in this repository on valid input | Code bug | Yes |
| Connection refused, DNS failure or timeout to another service | Dependency or network | No, unless the code lacks handling its documentation promises |
| Missing environment variable, bad credentials, permission denied | Configuration | No |
| Out of memory, disk full, evicted | Capacity | Only if the code clearly leaks or loads without limit |
| 4xx caused by a caller sending bad data | Correct behaviour | No |

# Rules

- Trust the deepest stack frame that belongs to this repository, not the last library frame.
- The most frequent error is not always the cause. Look for the earliest one in time.
- Look for the intended behaviour in the README, docstrings, type hints and API schema. Do not invent it.
- If the evidence does not support a code bug, say so. A wrong fix costs more than no fix.
