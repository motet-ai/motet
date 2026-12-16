---
name: drive-peek
description: Test skill that lists the names of up to three of the person's Google Drive files, read only, through the workspace's proxy.
---

# Drive peek

Use this skill to check that a skills bundle's script can read Google Drive as the
person, with their Lockbox sign-in, without holding the token.

```bash
python3 scripts/drive_peek.py
```

It prints one JSON object: `status` (Google's HTTP status), `files` (up to three
names) or `refused` (the proxy's or Google's reason).
