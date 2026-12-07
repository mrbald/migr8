---
name: review-change
description: Use for a fresh, independent review of a specific change against the original request.
---

Read the original request and inspect the actual change, including new files. Use the
implementer's check results to see what was exercised. Try the case most likely to
break the requested behavior.

Accept the change if it meets the goal. Say what you checked. If it fails, show how to
observe the failure and what should have happened. The implementer fixes it and you
verify the fix. If something important cannot be checked, say what is missing so the
owner can decide whether to accept that uncertainty.
