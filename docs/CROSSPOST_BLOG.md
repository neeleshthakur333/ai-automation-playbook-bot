# Blog cross-posting

Convert published Telegram reviews into Markdown and publish them to Dev.to.
The default input combines the repository's tested_repos.json and published_reviews.json.
The script reads the current public Telegram review so that setup edits are included.

~~~bash
# Generate all articles without publishing or changing crossposts.json
python3 scripts/crosspost_blog.py --dry-run --output-dir /workspace/telegram-ai-channel/blog-drafts

# One review or another input file
python3 scripts/crosspost_blog.py --dry-run --only webxtract
python3 scripts/crosspost_blog.py --dry-run --review /path/to/review.json

# Publish at most one review (default)
python3 scripts/crosspost_blog.py --platform devto
~~~

The live default limit is one review per run. Use the live command at most once a day.
--limit 0 removes the limit. --draft creates platform drafts; these are also recorded,
so a later run will not publish a second copy.

A review JSON file can contain name, repo, telegram_review (or posts.telegram_review),
and either the Telegram text or separate intro, setup, test and verdict fields.

## Credentials

- Dev.to: DEVTO_API_KEY.
- Hashnode: HASHNODE_TOKEN and HASHNODE_PUBLICATION_ID.

Hashnode has required a Pro publication for its GraphQL API since May 13, 2026:
https://hashnode.com/announcements/graphql-api. The endpoint is https://gql-beta.hashnode.com.
Live Hashnode publishing is therefore disabled unless --enable-hashnode-pro is passed.
Use that flag only when Neelesh has approved an existing Pro plan. For free Hashnode
publishing, paste a generated Markdown article into the web editor and set its canonical URL.

## State

crossposts.json records each platform separately. Commit and push it after a live run.
If a request times out, the entry remains pending or uncertain and is not retried
automatically. Check the platform first. If the article exists, record its ID and URL
with status published. If it does not exist, remove that platform's entry and rerun.
Before posting, the script also checks Dev.to for an existing article with the same canonical URL.

~~~bash
python3 -m unittest tests/test_crosspost_blog.py -v
~~~
