---
name: python-traceback
description: Read Python tracebacks and trace them to the faulty line. Use when logs contain "Traceback (most recent call last)" or a Python exception name.
---
# Steps

1. Read the last line for the exception type and message.
2. Walk up the frames to the deepest one inside this repository. Skip `site-packages` and the standard library.
3. Match the frame's path to a repository file by its last path segments. Containers often use another root, such as `/app`.
4. Open that function and its callers. Find the input or state that makes the line fail.
5. If the traceback says "During handling of the above exception" or "direct cause", start from the first exception.
6. Search for the same pattern elsewhere in the module, and mention it if you find it.

# Common causes

- `ZeroDivisionError`, or `IndexError` on `[0]`: an empty collection nobody considered.
- `AttributeError: 'NoneType'`: a lookup that found nothing and was not checked.
- `KeyError`: optional data treated as required.
- `RuntimeError: ... changed size during iteration`: shared state modified by another request.
