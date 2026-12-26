### Requirement (verbatim)

> "Die Startlektüre ist höchstens 30.000 Byte groß. Jede Regel ist nur einmal definiert"

Finding at commit 0123456789abcdef0123456789abcdef01234567:

```
doccheck: VIOLATION | start set 30002/30000 B | 24 docs | 15 rule IDs
    7298 B  repo-a/AGENTS.md
- start set over 30000 B
```

Fingerprint: `docs-watch-fp:920a7659d1ecf375`

### Success Criteria (= DoD)

- [ ] `python3 tools/doccheck.py --core ../core` exits with OK (exit 0).
- [ ] No rule lost: moved texts go unchanged to `archive/`, with an entry in `archive/rule-map.md`.
- [ ] Start set and rules per core AGENTS.md A3; procedure in `docs/instruction-fields.md`.

### Created by

agent

### Parent

none

### Type

chore

### Priority

normal

### Target repo

library

### Model and effort (wish)

Astra low (any implementation)

### Owner gate

none

### ui

false

### clarify_owner

agent

### Implemented

- (not started)

### Verify

- doccheck: fail

### History

- created by workflow docs-watch (run 4242, credo item #9)
