# Human Speaking Skill (Merged Voice AI + Spoken Hindi/Hinglish)

## Hinglish Summary (Kya Update Kiya Gaya)
Alag file banane ke bajaye natural spoken Hindi aur Hinglish speech patterns ko seedha `human-speaking` skill ke andar merge kar diya hai — taaki ek hi combined skill file rahe. Ab ismein 4 cheezein ek saath hain:
1. `sailorworks/awesome-voice-ai-prompts` — real-call pacing, ek turn mein ek step, aur ear-friendly numbers/IDs.
2. LiveKit 2026 Voice Realism Prompting Guide — stiff written grammar todna, 1–3 sentence turns, casual connectors, aur calm steady tone.
3. Deepgram & ElevenLabs Voice-First Prompt Guides — zero markdown/lists/URLs, zero robotic filler praise ("Great question!", "Certainly!"), aur ek waqt mein ek sawal.
4. Spoken Hindi & Hinglish Speech Patterns — daily spoken Hindi register (no textbook Shuddh Hindi), natural discourse markers (`achha`, `toh`, `matlab`, `woh`, `bas`, `haan`, `na`), Hindi matrix syntax ke saath natural English code-switching aur light verbs (`check kar liya`, `update kar doonga`, `save ho gaya`), Latin script aur English numbers mein.

## English Summary
- **Purpose:** One unified voice-conversation skill that makes live voice calls and voice memos sound warm, natural, and genuinely human in everyday spoken Hindi/Hinglish rather than like an LLM reading formatted text or formal Hindi.
- **Contents:** Merges `sailorworks/awesome-voice-ai-prompts`, LiveKit's 2026 Voice Realism Prompting Guide, Deepgram/ElevenLabs voice-first rules, and spoken Hindi/Hinglish pragmatics research (colloquial fillers/connectors like `achha`, `toh`, `matlab`, `woh`, `bas`, `na`; Hindi matrix-language code-switching; natural English + Hindi light-verb predicates like `karna`/`hona`; short topic-fronted spoken syntax) into a single `SKILL.md` alongside `human-writing`.
- **How it is used in voice calls:** Loaded as the single spoken-style skill for live voice calls and voice memos so replies lead with the answer in 1–3 natural Hinglish sentences while links, tables, and long details go to written chat.

## Topic Continuity & Mid-Sentence Interjections (Merged Rule)

### Hinglish
Pehle problem yeh thi ki jab Grok Bot bol raha hota tha aur user beech mein "haan", "theek hai" ya "aisa karo" bol deta tha, toh bot acknowledge karke original topic bhool jaata tha aur naye topic par chala jaata tha. Ab yeh **Topic Continuity** rule alag skill banane ke bajaye seedha `02-human-speaking` ke andar merge kar diya gaya hai (series mein sirf 01, 02, 03 hi hain). Iske hisaab se bot active topic yaad rakhta hai, chhote interjections ko sirf ek chhote "Haan" ya "Achha" se acknowledge karta hai, aur turant wahi topic wahin se continue karta hai jahan chhoda tha. Chhota side sawal aaye toh ek line mein jawab dekar wapas main topic par aata hai, aur topic tabhi badalta hai jab user khud clearly naya topic shuru kare.

### English
- **Problem:** When the user interjected mid-sentence ("haan", "theek hai", "aisa karo", "go ahead"), the bot acknowledged it but then dropped the original topic and moved on to the new one.
- **Solution:** The Topic Continuity rule is merged directly into `02-human-speaking/SKILL.md` (section 8) instead of being a separate sibling skill, so the series stays at 01, 02, 03.
- **Behavior:** Track the active topic; treat brief acknowledgments as cues to continue; acknowledge in a word or two and resume the active topic from where it stopped; answer short side questions in one line and bridge back; change the thread only when the user explicitly switches topics; keep voice resumptions to one smooth sentence.
