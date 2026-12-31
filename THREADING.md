# Publishing threaded reviews

Every daily pipeline run must publish its Telegram and Bluesky review with this helper. Do not copy an older `publish_*_review.py` script.

## Daily pipeline

1. After the full tool test passes, write and check the review with the human-writing skill.
2. Save a JSON file such as `/workspace/tool-tests/<slug>/review-publish.json`. All text fields are plain text; the helper escapes them for Telegram.

```json
{
  "name": "Tool name",
  "repo": "https://github.com/owner/tool",
  "setup": [
    "Cloned the repo: `git clone --depth 1 https://github.com/owner/tool`",
    "Ran `npm test` in the repo."
  ],
  "problem": "The problem the tool addresses and where we found it.",
  "test": ["Measured result from our test."],
  "limitations": "What failed or needs care.",
  "cost": "Actual cost, API key requirements and setup.",
  "founder_verdict": "Founder and C-suite verdict.",
  "verdict": "Our final recommendation.",
  "source_url": "https://example.com/original-source",
  "photo": "/workspace/tool-tests/<slug>/screenshot.png",
  "caption": "What the screenshot shows.",
  "author_bluesky": "author.bsky.social",
  "author_x": "author_handle",
  "alt": "Description of the screenshot for Bluesky.",
  "bluesky_text": "🧪 Short test result.\nhttps://t.me/AIAutomationPlaybook"
}
```

Required fields: `setup` (required for every daily review, including dry runs), `name`, `repo`, `photo`, `test`, `verdict`. Other fields are optional. Include the problem, test results, cost and founder/C-suite verdict for the daily pipeline.

3. Preview first:

```bash
python3 /workspace/telegram-ai-channel/post.py /workspace/tool-tests/<slug>/review-publish.json --review --dry-run
```

4. Publish once:

```bash
python3 /workspace/telegram-ai-channel/post.py /workspace/tool-tests/<slug>/review-publish.json --review
```

Add `--poll` only when an additional reader poll is wanted. `--no-bluesky` skips Bluesky.

The helper adds emojis, a clickable tool link in the text and a comment prompt. Channel posts must not use inline keyboards or other `reply_markup`, because Telegram hides the comment button on posts with an inline keyboard. It mentions reactions only if the channel has reactions enabled. It also updates `tested_repos.json` and copies the published review to the GitHub repo's `published_reviews.json`, giving the automatic comment responder context. Preserve any additional founder/test details by merging them into the existing entry in `tested_repos.json`, then append the YouTube script as before.

## Finding the original announcement

- The GitHub Actions auto-poster keeps `posted_urls.json` as the existing list of URLs and stores message details separately in `post_messages.json` in `neeleshthakur333/ai-automation-playbook-bot`.
- Keys are lowercase `github.com/owner/repo`. Each entry contains `telegram.message_id` and, when cross-posted, `bluesky.uri` and `bluesky.cid`.
- `review_thread.find_announcement(repo_url)` reads the latest private mapping from GitHub using `GH_TOKEN`. If an entry or platform is missing, it searches the public Telegram preview and public Bluesky feed. Only posts recognized as announcements are used.
- If an announcement exists, both the Telegram screenshot and the written review reply to it. Bluesky replies to the matching Bluesky announcement, with the screenshot attached.
- If no Telegram announcement exists, the screenshot is posted first and the review replies to that screenshot. If no Bluesky announcement exists, Bluesky gets one post with the screenshot.

## Organised format

- `setup` is a non-empty JSON list of short steps taken from the actual test: cloning, installing and running the tool. Wrap individual commands in backticks to show them as code. Plain command strings are also shown as code. The publisher renders these as a numbered "⚙️ Setup" section after "What we tried". Both `--dry-run` and publishing refuse a review when `setup` is missing or empty.
- The review photo and written review each start with a clickable GitHub link and, when available, "📦 Original repo post". The photo links to the full review, and the full review links to the screenshot.
- After publishing, the helper edits the original announcement, if there is one, to add "🧪 Hands-on review: <link>". It preserves the announcement's existing text and formatting and does not add buttons.
- The canonical index is `docs/CHANNEL_INDEX.md` on GitHub. The auto-poster adds each announcement; the review publisher adds the review photo and text and links the related rows. The local publisher writes through the GitHub API using `GH_TOKEN`, retries conflicts with the latest file, and mirrors the result to `/workspace/telegram-ai-channel/CHANNEL_INDEX.md`. It also saves public test history to the repo's `tested_repos.json`.
- The auto-poster skips any repo already recorded in `posted_urls.json`, `post_messages.json`, `tested_repos.json`, `published_reviews.json` or the channel index. URLs are normalised, so case changes, trailing slashes and `.git` do not bypass this check. A review of an already announced tool is still published under that announcement.

The local publisher copies are saved in `publisher/` in this repo. When changing shared `channel_index.py`, copy it to both the repo root and `/workspace/telegram-ai-channel/`. Keep `publisher/` in sync with the active local files.

## Author tags

`author_bluesky` and `author_x` are optional. Supply them only when you have confirmed that the account belongs to the tool's author or organisation. A full handle, an `@` prefix, or a profile URL is accepted.

- Bluesky: the publisher resolves `author_bluesky` to an account. If it is omitted, it checks the GitHub owner's profile and social links, then the README, then Bluesky search. A README link must identify the project/author's own account or be corroborated by the Bluesky profile. Search results must link back to the GitHub owner or repository, or use the custom domain listed as the owner's website. If no account is confirmed, or several accounts match, the post is published without a tag. A confirmed account gets a real Bluesky mention facet containing its DID. If custom Bluesky text has no room for the tag, leave room or accept that the publisher will omit the tag and warn.
- X: after publishing, the helper saves ready-to-post text to `/workspace/tool-tests/<slug>/x-post.txt`. The slug comes from the review JSON's or screenshot's directory under `/workspace/tool-tests/`, falling back to the repository name. The text includes `@handle` from `author_x`, or from the X account listed on the GitHub owner's profile if that field is omitted. If neither is known, it saves the text without a tag. This file does not publish anything to X.
- Dry runs preview both texts and do not write `x-post.txt`. Lookup failures do not prevent the review from publishing.

## Retries

If linking or indexing fails after publication, rerun the same `--review` command. It retries only unfinished steps without sending the review again.

Progress is saved in `/workspace/telegram-ai-channel/review-state/`. Rerunning the same command resumes missing steps and skips completed ones. If a step is marked `pending` after an uncertain network failure, check the live channel before changing that state; do not delete the state file or publish a replacement manually.

Older callers remain compatible: `post.py <file> <source_url>` automatically threads and formats the review, and publishers that reuse `publish_brijr_review.req` / `bx` also add replies automatically. The `--review` command above is still the required default. The older command with a source URL requires a repeated `--setup` option for each setup step and also indexes the post.

## Comments

`.github/workflows/comment_replies.yml` runs every 3 hours and automatically replies using saved post facts. It needs no daily pipeline action. Its state is `comment_state.json` in the GitHub repo. Do not run a second live copy locally.
