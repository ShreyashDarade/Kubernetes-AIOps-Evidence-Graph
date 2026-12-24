---
name: fix-review
description: Judge whether a change really fixes the reported failure without side effects. Use for every review.
---
# Check

1. **Cause:** does the change remove the root cause, or only the symptom?
2. **Generality:** would it hold for other inputs of the same kind, or only for the probe's?
3. **Correctness:** does the new behaviour match the documentation and types?
4. **Callers:** open every caller of the changed code. Does each still get what it expects?
5. **Hidden failure:** does the change swallow an error that someone needs to see?
6. **Scope:** is every changed line needed?

Reject only for a concrete problem you can point to, with the file and what goes wrong. Do not reject
for style, naming or possible future improvements.
