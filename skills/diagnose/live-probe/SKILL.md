---
name: live-probe
description: Write the HTTP request that reproduces a failure on a freshly started server. Use whenever you produce a diagnosis.
---
# What the probe is for

The probe is sent to a new local copy of the service, before and after the fix. It has to fail for
the reported reason before, and return the correct answer after.

# Rules

- The server has just started and holds no data from production. Choose a request that fails in that state.
- Use one request. If the bug needs earlier requests to set it up, say that it cannot be reproduced.
- `failure_status` is what the server returns today. An unhandled exception is usually 500.
- `failure_log` is text copied exactly from the logs, specific enough to identify this bug. Use the
  exception type, such as `ZeroDivisionError`. Never use a generic word like "error".
- `expected_status` and `expected_text` come from documentation, schemas or neighbouring code, never from a guess.
- Set `expected_text` only when the correct body is documented. Keep it short, and remember that JSON
  servers differ in spacing: `"average":0.0` and `"average": 0.0` are different text. Prefer the value alone.
- Never write a probe that sends mail, charges money or calls another system.
