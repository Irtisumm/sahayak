---
name: json-key-hygiene
description: "Normalise JSON object keys: trim whitespace, snake_case, values untouched."
version: 0.1.0
author: sahayak-demo (auto-extracted from run transcript)
license: MIT
platforms: [windows, linux, macos]
metadata:
  provenance: auto-extracted
  source_run_steps: 3
  hermes:
    tags: [json, normalisation, demo]
---

# JSON key hygiene

PROCEDURE-CODE: ZK-4417

## Procedure (recorded, not hand-written)
1. **strip_whitespace** — trim leading/trailing space on every key
2. **normalise_keys** — lowercase and join on '_' after removing punctuation
3. **preserve_values** — copy values unchanged

## Executable steps
```json
[
  {
    "action": "strip_whitespace",
    "detail": "trim leading/trailing space on every key"
  },
  {
    "action": "normalise_keys",
    "detail": "lowercase and join on '_' after removing punctuation"
  },
  {
    "action": "preserve_values",
    "detail": "copy values unchanged"
  }
]
```
