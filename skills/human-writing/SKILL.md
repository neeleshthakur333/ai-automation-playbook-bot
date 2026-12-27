---
name: Human Writing
description: Use this skill before publishing any Telegram post, article, caption, or public write-up to strip AI-sounding patterns (based on Wikipedia's Signs of AI writing) and make the writing sound natural and human.
---

# Human Writing (Anti-AI-Slop Checklist)

Based on Wikipedia's [Signs of AI writing](https://en.wikipedia.org/wiki/Wikipedia:Signs_of_AI_writing) field guide. Run this pass on every post, caption, article, or draft before publishing so the text reads like a knowledgeable human wrote it.

## 1. Cut "AI vocabulary" words
Never stack or lean on overused LLM buzzwords. Replace them with plain, concrete words:
- **Avoid**: Additionally (especially starting a sentence), align with, boasts (meaning "has"), bolstered, crucial, deep dive, delve, emphasizing, enduring, enhance, fostering, garner, highlight (as a verb), interplay, intricate/intricacies, landscape (abstract), meticulous/meticulously, pivotal, robust, showcase, tapestry, testament, underscore (figurative), valuable, vibrant.
- Also avoid faux-scientific filler (causal, empirical, correlate) unless citing an actual study.

## 2. Use plain "is / are / has" verbs
- Write **is**, **are**, and **has** instead of inflated substitutes like *serves as a*, *stands as a*, *marks a*, *functions as*, *operates as*, *represents a*, *boasts*, *features*, *maintains*, *offers*.
- Example: write "Sim is an open-source workflow tool with 280+ integrations" instead of "Sim serves as a robust automation platform boasting over 280 integrations."

## 3. Kill negative parallelisms
Do not rely on canned contrast formulas:
- Avoid **"Not just X, but also Y"** / **"Not only X, but Y"**
- Avoid **"Not X, but Y"** ("It's not a wrapper, it's a platform")
- Avoid forced **"Y rather than X"** contrasts.
State what the thing actually does directly.

## 4. Break the "Rule of Three" & canned lists
- Do not force every sentence into three adjectives or three parallel clauses ("fast, scalable, and reliable").
- Vary sentence length and structure naturally. Use 1–2 specifics instead of a padded trio.
- Avoid repetitive **Bold Label: description** vertical bullet lists on every post. Write short, natural paragraphs when prose reads better.

## 5. Cut hype, vague significance & outline conclusions
- No inflated legacy/trend claims ("reshaping the industry", "marks a pivotal shift", "changing the future of work").
- No vague attributions ("experts say", "many founders believe", "growing interest"). Name the actual repo, builder, or source, or cut the claim.
- No textbook "Challenges and Future Prospects" wrap-up sentences at the end. End cleanly on a concrete takeaway or link.

## 6. Keep formatting clean and human
- Use **sentence case** for headlines and section titles, not Title Case on every word.
- Use **bold** sparingly — only for the title or one key phrase, never scattered across prose.
- Do not put an emoji at the start of every heading or bullet line.
- Use straight quotes (`"` `'`), never curly quotes (`“` `”` `’`).
- Strip tracking parameters (`utm_source=`, etc.) from every URL before publishing.
- Never leave placeholder text, meta-commentary, or chatbot sign-offs ("Here is your post", "Let me know if you want changes").

## 7. Final human check (before publishing)
Read the draft out loud once:
1. Would a real builder or founder actually write this sentence in a Telegram channel?
2. Does every claim have a verified fact, number, or link behind it?
3. If a sentence adds zero concrete information, delete it.
