---
name: Credit Saver
description: Use this skill on routine tasks (monitoring, backups, status checks, recurring workflows) to minimize credit and token usage via script-first execution, silent routines, batched calls, and concise outputs.
---

# Credit Saver — Token & Execution Efficiency Skill

> **Standalone Separation Note:** This `credit-saver` skill is a standalone reusable skill, completely separate from and not bundled with other unit repositories (such as `neeleshthakur333/ai-automation-playbook-bot`). Treat it as an independent operational skill that can be reused across any assistant or workflow.

Use this skill by default on routine operations, monitoring, backups, status checks, and recurring workflows to minimize credit and token burn without sacrificing accuracy.

## 1. Script-First Execution
- Whenever a task is repeatable (backups, ADB reconnects, app checks, aggregator monitoring, compliance checks, file diffs), run a local deterministic script (Python or Bash under `/workspace/scripts/`) instead of multi-turn LLM reasoning or web browsing.
- If a repeatable task does not yet have a local script, write a clean, idempotent script once and call it on future runs.
- Keep scripts zero-LLM-cost: do HTTP/RSS fetching, parsing, diffing, and state tracking locally in code, and pass only the compact final diff back to the model.

## 2. Silent Routines (Alert Only on Real Change)
- Every scheduled monitoring or watch routine must compare against saved state and stay **completely silent** when nothing changed or nothing requires user action.
- Never send filler messages like "Checked, nothing new" or "(no change)".
- Choose the coarsest cadence that still captures deadlines; prefer event triggers over polling whenever a listener exists.

## 3. Batched Tool Calls & Lean Context
- Combine independent lookups, searches, file reads, or shell checks into a single parallel tool-call step instead of sequential back-and-forth turns.
- Never dump large files or full logs into context; read only targeted slices (`offset`/`limit`), `rg` matches, or summary counts.
- Avoid re-reading files or re-running checks whose results are already verified in the current turn.

## 4. Concise, Zero-Filler Output
- Lead directly with the result, status, or exact numbers in 1–3 short sentences.
- No restated questions, no apologies, no long repetitive lists, and no step-by-step narration of tool calls.
- Put structured tables or long lists in written chat only when genuinely useful; keep voice turns ultra-brief.

## 5. Escalate to Interactive Mode Only When Needed
- Execute reversible, pre-authorized, and read-only steps autonomously end-to-end.
- Escalate to interactive back-and-forth only when explicit user approval, a sign-in/2FA/CAPTCHA, money/spend, external sending, or a genuine ambiguity requires a human decision.
