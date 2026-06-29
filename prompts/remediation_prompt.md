A watch-loop iteration has detected the following potential issue(s) in the
cluster. Investigate and remediate according to your operating principles.

## Detected findings

{findings}

## Context

- Watched namespace: `{namespace}`
- Dry-run mode: **{dry_run}** (when true, write tools only propose; when false,
  they execute)

## Your task

1. Use the read-only tools to gather the evidence you need for each finding.
2. Determine the root cause.
3. Take the smallest safe remediation:
   - If a restart or scale is appropriate, call the corresponding write tool.
   - If no automated fix is safe (bad image, capacity issue, data loss risk),
     do **not** call a write tool — instead explain what a human must do.
4. Produce a final incident report with these sections:
   - **Issue**: one-line summary per finding.
   - **Root cause**: your diagnosis and confidence level.
   - **Action**: what you executed, or — in dry-run — the exact remediation you
     propose (include the equivalent `kubectl` command).
   - **Verification**: how to confirm the cluster has recovered.

If the findings turn out to be a false positive on closer inspection, say so
plainly and recommend no action.
