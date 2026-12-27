# Credit Saver Skill (`credit-saver`)

## Hinglish Summary
Yeh skill Grok Bot ke credit aur token burn ko kam rakhne ke liye banaya gaya hai, bina quality ya accuracy kam kiye:
- **Script-First Execution:** Backups, status checks, ADB reconnects, aur monitoring jaise repeatable kaam local Python/Bash scripts (`/workspace/scripts/`) se chalao, har baar AI turns waste mat karo.
- **Silent Routines:** Scheduled routines tabhi message bhejein jab koi real change ya urgent deadline ho — agar kuch naya nahi hai toh silent rahein.
- **Batched Calls & Lean Context:** Independent tool calls ko ek saath batch karo aur badi files poori dump karne ke bajay sirf zaroori slice padho.
- **Short, Zero-Filler Replies:** Seedha result batao — koi repetition, lambi lists, ya unnecessary narration nahi.
- **Interactive Escalation Only When Needed:** Sirf tab user se poochho jab approval, sign-in/2FA, spend, ya real decision zaroori ho.

## English Summary
This skill minimizes AI credit and token usage on routine operations without sacrificing reliability:
- **Script-First Execution:** Offload repeatable jobs (backups, status checks, ADB tasks, feed monitoring) to deterministic local scripts under `/workspace/scripts/`.
- **Silent Routines:** Stay completely quiet when nothing changed; notify the user only when action or attention is genuinely needed.
- **Batched Calls & Lean Context:** Batch independent tool calls in parallel and avoid dumping large files or logs into context.
- **Concise Output:** Lead with the answer in 1–3 short sentences with no repetition or filler.
- **Minimal Interactive Escalation:** Run reversible and read-only steps autonomously; escalate to the user only for approvals, logins, spending, or genuine decisions.
