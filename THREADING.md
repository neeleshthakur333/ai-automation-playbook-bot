# Publishing threaded reviews

Every daily pipeline run must publish its Telegram and Bluesky review with this helper. Do not copy an older \`publish_*_review.py\` script.

## Daily pipeline

1. After the full tool test passes, write and check the review with the human-writing skill.
2. Save a JSON file such as \`/workspace/tool-tests/<slug>/review-publish.json\`. All text fields are plain text; the helper escapes them for Telegram.

\`\`\`json
{
  "name": "Tool name",
  "repo": "https://github.com/owner/tool",
  "problem": "The problem the tool addresses and where we found it.",
  "test": ["Measured result from our test."],
  "limitations": "What failed or needs care.",
  "cost": "Actual cost, API key requirements and setup.",
  "founder_verdict": "Founder and C-suite verdict.",
  "verdict": "Our final recommendation.",
  "source_url": "https://example.com/original-source",
  "photo": "/workspace/tool-tests/<slug>/screenshot.png",
  "caption": "What the screenshot shows.",
  "alt": "Description of the screenshot for Bluesky.",
  "bluesky_text": "🧪 Short test result.\nhttps://t.me/AIAutomationPlaybook"
}
\`\`\`

Required fields: \`name\`, \`repo\`, \`photo\`, \`test\`, \`verdict\`. Other fields are optional. Include the problem, test results, cost and founder/C-suite verdict for the daily pipeline.

3. Preview first:

\`\`\`bash
python3 /workspace/telegram-ai-channel/post.py /workspace/tool-tests/<slug>/review-publish.json --review --dry-run
\`\`\`

4. Publish once:

\`\`\`bash
python3 /workspace/telegram-ai-channel/post.py /workspace/tool-tests/<slug>/review-publish.json --review
\`\`\`

Add \`--poll\` only when an additional reader poll is wanted. \`--no-bluesky\` skips Bluesky.

The helper adds emojis, a clickable tool link in the text and a comment prompt. Channel posts must not use inline keyboards or other `reply_markup`, because Telegram hides the comment button on posts with an inline keyboard. It mentions reactions only if the channel has reactions enabled. It also updates \`tested_repos.json\` and copies the published review to the GitHub repo's \`published_reviews.json\`, giving the automatic comment responder context. Preserve any additional founder/test details by merging them into the existing entry in \`tested_repos.json\`, then append the YouTube script as before.

## Finding the original announcement

- The GitHub Actions auto-poster keeps \`posted_urls.json\` as the existing list of URLs and stores message details separately in \`post_messages.json\` in \`neeleshthakur333/ai-automation-playbook-bot\`.
- Keys are lowercase \`github.com/owner/repo\`. Each entry contains \`telegram.message_id\` and, when cross-posted, \`bluesky.uri\` and \`bluesky.cid\`.
- \`review_thread.find_announcement(repo_url)\` reads the latest private mapping from GitHub using \`GH_TOKEN\`. If an entry or platform is missing, it searches the public Telegram preview and public Bluesky feed. Only posts recognized as announcements are used.
- If an announcement exists, both the Telegram screenshot and the written review reply to it. Bluesky replies to the matching Bluesky announcement, with the screenshot attached.
- If no Telegram announcement exists, the screenshot is posted first and the review replies to that screenshot. If no Bluesky announcement exists, Bluesky gets one post with the screenshot.

## Retries

Progress is saved in \`/workspace/telegram-ai-channel/review-state/\`. Rerunning the same command resumes missing steps and skips completed ones. If a step is marked \`pending\` after an uncertain network failure, check the live channel before changing that state; do not delete the state file or publish a replacement manually.

Older callers remain compatible: \`post.py <file> <source_url>\` automatically threads and formats the review, and publishers that reuse \`publish_brijr_review.req\` / \`bx\` also add replies automatically. The \`--review\` command above is still the required default.

## Comments

\`.github/workflows/comment_replies.yml\` runs every 3 hours and automatically replies using saved post facts. It needs no daily pipeline action. Its state is \`comment_state.json\` in the GitHub repo. Do not run a second live copy locally.
