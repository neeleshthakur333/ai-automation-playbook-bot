# AI Automation Playbook pipeline: skills and where each stage runs

This file tells the Playbook bot (and anyone maintaining the repo) which skill
runs at which stage, with which settings. The goal is one closed loop with no
manual step:

```
discovery -> validate -> challenge -> test -> claim-check -> human-writing -> publish -> log -> next run
```

## Where each stage runs

| Stage | Runs in | Skill(s) |
|---|---|---|
| 1. Discovery | GitHub Actions `daily_post.yml` (3x/day) **and** the Playbook bot's daily ~9 PM routine | `skills/last30days` via `scripts/discover_topics.py` |
| 2. Validation | Playbook bot routine (agent) | `/workspace/founder-skills/claude-skills-founder` |
| 3. C-suite challenge | Playbook bot routine (agent) | `/workspace/founder-skills/founder-mode` |
| 4. Build and end-to-end test | Playbook bot routine on the shared box (agent) | skills.sh execution skills + `skills/webapp-testing` via `scripts/smoke_webapp.py` |
| 5a. Claim check (quality gate) | GitHub Actions auto-poster (announcements) **and** Playbook bot routine (reviews) | `skills/content-research-and-sourcing` via `scripts/claim_check.py` |
| 5b. Human writing, publish, log | GitHub Actions auto-poster (announcements); Playbook bot routine (hands-on reviews) | `skills/ai-personal-skills/01-human-writing` |

GitHub Actions cannot run an agent, so the agent-only parts of each skill
(reading, judging, rewriting prose) are written here as instructions for the
Playbook bot. The mechanical parts run as scripts.

## Stage 1: Discovery (last30days, free sources only)

Automatic in GitHub Actions, before each auto-post:

```bash
python3 scripts/discover_topics.py            # scheduled runs: writes discovery/topic_queue.json if changed
python3 scripts/discover_topics.py --dry-run  # manual dry run: prints, writes nothing
```

Settings enforced by the script:

- Engine: `skills/last30days/scripts/last30days.py --research-only <topic> --search reddit,hackernews --web-backend none --no-browser-cookies --quick --emit json --auto-resolve`
- Environment: only PATH/locale are passed through. `TELEGRAM_BOT_TOKEN`, `GH_TOKEN`, `GITHUB_TOKEN`, Bluesky secrets are **not** passed to the engine. `FROM_BROWSER=off`, `LAST30DAYS_ENGINE=python` (no binary download), `LAST30DAYS_NO_STAR_PROMPT=1`, `LAST30DAYS_HOST=grok-bot`.
- No paid keys (ScrapeCreators, Brave, Serper, OpenAI, xAI, X API) and no browser cookies.
- Also tries Reddit public RSS for r/AI_Agents, r/automation, r/LocalLLaMA, r/n8n, r/selfhosted.
- Drops anything already in `posted_urls.json`; ranks items that link a GitHub repo first.
- Rewrites `discovery/topic_queue.json` only when the candidate set or source status changed (credit-saver: quiet when nothing is new). The workflow commits it next to `posted_urls.json`.

Playbook bot, in its daily routine:

1. `git pull` the repo and read `discovery/topic_queue.json`. Prefer its `github_repos` entries that are not in `posted_urls.json`, `post_messages.json`, `tested_repos.json`, `published_reviews.json` or `/workspace/telegram-ai-channel/tested_repos.json`.
2. X/Twitter: GitHub Actions has no free X source. If the bot session has Grok Bot's free built-in X tools (namespace `x`), fetch posts as described in `skills/last30days/references/grok-bot-x.md`, save the `last30days-x-posts/1` envelope to a file, and run `python3 scripts/discover_topics.py --x-posts <file>`. Never use browser cookies or a paid X API.
3. If Reddit shows `unreachable` (Reddit blocks some networks with 403/429), continue with Hacker News, X and `posted_urls.json`. Do not try to log in to Reddit.

## Stage 2 and 3: Validation and challenge (unchanged)

Apply `claude-skills-founder`, then the `founder-mode` boardroom. Save the verdict to `/workspace/tool-tests/<slug>/founder-review.md`.

## Stage 4: Build and end-to-end test (webapp-testing)

After the real end-to-end run of a tool, if the tool has a web UI or local playground, capture browser evidence with the webapp-testing method (headless Chromium, wait for load, screenshot, console logs):

```bash
# server already running
python3 scripts/smoke_webapp.py --url http://localhost:4173 --out /workspace/tool-tests/<slug>/smoke

# or let the skill's helper start and stop the server
python3 scripts/smoke_webapp.py --server "npm run dev" --port 5173 --url http://localhost:5173 --out /workspace/tool-tests/<slug>/smoke
```

- Saves `screenshot.png`, `console.log`, `smoke.json` in the output folder. Exit code 0 = page loaded with HTTP < 400, 2 = failed.
- Uses Python Playwright if installed, otherwise Google Chrome through the DevTools protocol with the standard library only.
- Only localhost/file URLs are allowed unless `--allow-remote` is passed.
- Stop temporary servers afterwards. Put the screenshot and any console errors in the test report; console errors belong in the honest review.
- CLI-only tools: keep using terminal logs and timings as evidence.

This runs on the shared box, not in GitHub Actions, because each tool needs its own install and the runner should not execute untrusted third-party code next to the posting secrets.

## Stage 5: Quality gate (content-research-and-sourcing)

Rule from the skill: AI-written claims are guilty until verified against a primary source; if a claim cannot be verified, soften it or block the post.

**Announcements (GitHub Actions):** `auto_post.py` runs `claim_check` on both the Telegram and Bluesky text before sending. It checks the repo exists and is public, the star count, and the license against the GitHub API data, and softens hype words. A blocked candidate is skipped and the next candidate is tried. Nothing is posted if every candidate is blocked.

**Hands-on reviews (Playbook bot):** before human-writing and publishing, save the drafts as `telegram-review.txt` and `bluesky-review.txt` in `/workspace/tool-tests/<slug>/` and run:

```bash
python3 scripts/claim_check.py --dir /workspace/tool-tests/<slug> --repo https://github.com/<owner>/<repo> --json /workspace/tool-tests/<slug>/claim-check.json
# or per file:
python3 scripts/claim_check.py --draft telegram-review.txt --repo <url> --evidence test-report.md --evidence run.log --out telegram-review.checked.txt
```

- Exit 0: publish (use the softened text if the verdict is `softened`).
- Exit 2: blocked. Fix the claim from the evidence, or remove/soften the sentence, then run the check again. If it still fails, do not publish; note it in chat.
- Measured numbers (timings, test counts, sizes) must appear in the evidence files, allowing rounding and unit conversion. Keep raw logs so true numbers are not blocked.
- Then apply `human-writing`, publish to Telegram and Bluesky, update `tested_repos.json`, append the YouTube script segment, and continue with the next run.

## Publishing organised posts

- **Announcements:** `auto_post.py` puts the clickable GitHub link in the message and uses no inline keyboard, so comments remain available. It checks `posted_urls.json`, `post_messages.json`, `tested_repos.json`, `published_reviews.json` and `docs/CHANNEL_INDEX.md` before posting, and refreshes these from GitHub during Actions runs. A repo with an existing announcement or review is skipped.
- **Hands-on reviews:** publish with `post.py <review-publish.json> --review`. The JSON must include `setup`, a non-empty list of short real steps from the test, alongside `name`, `repo`, `photo`, `test` and `verdict`. See `THREADING.md` for the complete JSON. Include the setup steps in the claim check and apply human-writing to them.
- After a review is sent, the helper automatically links the screenshot, review and original announcement, and edits the original announcement to add the review link. Do not edit or repost existing channel messages manually.
- Both publishers update `docs/CHANNEL_INDEX.md`. Actions merges concurrent history and index changes before pushing; the local review publisher uses GitHub SHA retries and mirrors the index to `/workspace/telegram-ai-channel/CHANNEL_INDEX.md`.
- If linking or indexing reports an error, rerun the same review command to finish the remaining steps. Do not create a new post.

- **Author tags:** daily review JSON may include verified `author_bluesky` and `author_x` fields. The review publisher otherwise looks for confirmed accounts linked by the GitHub owner or project. It adds a real Bluesky mention and saves X text to `/workspace/tool-tests/<slug>/x-post.txt` without posting to X. Never supply a guessed account. See `THREADING.md`.

## Credit-saver

Script first, agent only where judgement is needed. Discovery stays quiet when the queue is unchanged. Dry runs never publish and never change history.
