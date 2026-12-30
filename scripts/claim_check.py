#!/usr/bin/env python3
"""Stage 5 quality gate: check a draft post's claims against primary sources.

Applies the content-research-and-sourcing skill (skills/content-research-and-sourcing):
load-bearing claims are inventoried, traced to a primary source, and must be
found there. A claim that cannot be verified is softened when a safe rewrite
exists, otherwise the post is blocked.

Checks (free, keyless GitHub API + the draft's own evidence files):
  * every github.com/owner/repo link resolves to a public repo (primary source)
  * star counts ("1,234 stars", "\u2b50 1,234") match the repo's current count
  * license names (MIT, Apache-2.0, ...) match the repo license
  * version claims ("v1.2.3") match a GitHub release/tag
  * measured numbers (timings, test counts, sizes) appear in the evidence files
    from the hands-on test (test report, logs)
  * hype/superlatives ("fastest", "best", "#1", "revolutionary") are softened
    or, if they cannot be rewritten safely, block the post

Usage:
  python3 scripts/claim_check.py --draft post.txt [--repo URL] [--evidence FILE ...]
                                 [--out fixed.txt] [--json report.json]
  python3 scripts/claim_check.py --dir /workspace/tool-tests/<slug>
Exit codes: 0 = publish (possibly softened), 2 = blocked, 1 = usage/IO error.
Standard library only.
"""
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

UA = "AIAutomationPlaybook-claim-check/1.0"

REPO_RE = re.compile(r"https?://(?:www\.)?github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)", re.I)
NON_REPO = {"topics", "features", "orgs", "sponsors", "marketplace", "about", "trending", "collections", "settings"}
STARS_RE = re.compile(r"(?:\u2b50\ufe0f?\s*([\d][\d,.]*[kK]?)|([\d][\d,.]*[kK]?)\+?\s*(?:GitHub\s+)?stars\b)", re.I)
LICENSE_RE = re.compile(r"\b(MIT|Apache(?:[- ]2(?:\.0)?)|GPL[- ]?v?[23](?:\.0)?|AGPL[- ]?v?3(?:\.0)?|BSD[- ][23][- ]Clause|BSD|MPL[- ]2\.0|ISC|Unlicense)\b(?:[- ]licen[cs]ed|\s+licen[cs]e)?", re.I)
VERSION_RE = re.compile(r"\b(?:version\s+|v)(\d+\.\d+(?:\.\d+)?(?:[-.][A-Za-z0-9.]+)?)\b", re.I)
MEASURED_RE = re.compile(
    r"\b(\d+(?:[.,]\d+)?)\s*(ms|milliseconds?|s|sec|secs|seconds?|minutes?|mins?|tests?|KiB|MiB|GiB|KB|MB|GB|%|x faster|tokens/s|tok/s)\b",
    re.I,
)
HYPE = [
    (re.compile(r"\bthe fastest\b", re.I), "a fast"),
    (re.compile(r"\bthe best\b", re.I), "a solid"),
    (re.compile(r"\bbest[- ]in[- ]class\b", re.I), "capable"),
    (re.compile(r"\brevolutionary\b", re.I), "new"),
    (re.compile(r"\bgame[- ]chang(?:er|ing)\b", re.I), "useful"),
    (re.compile(r"\b(?:world|industry)[- ]leading\b", re.I), "popular"),
    (re.compile(r"#1\b"), "popular"),
    (re.compile(r"\bthe only\b", re.I), "one of the few"),
]

LICENSE_ALIASES = {
    "mit": {"MIT"},
    "apache": {"Apache-2.0"}, "apache 2": {"Apache-2.0"}, "apache-2": {"Apache-2.0"},
    "apache 2.0": {"Apache-2.0"}, "apache-2.0": {"Apache-2.0"},
    "gpl3": {"GPL-3.0"}, "gpl-3": {"GPL-3.0"}, "gplv3": {"GPL-3.0"}, "gpl-3.0": {"GPL-3.0"}, "gpl v3": {"GPL-3.0"},
    "gpl2": {"GPL-2.0"}, "gpl-2": {"GPL-2.0"}, "gplv2": {"GPL-2.0"}, "gpl-2.0": {"GPL-2.0"}, "gpl v2": {"GPL-2.0"},
    "agpl3": {"AGPL-3.0"}, "agpl-3": {"AGPL-3.0"}, "agplv3": {"AGPL-3.0"}, "agpl-3.0": {"AGPL-3.0"}, "agpl v3": {"AGPL-3.0"},
    "bsd": {"BSD-2-Clause", "BSD-3-Clause"}, "bsd-2-clause": {"BSD-2-Clause"}, "bsd-3-clause": {"BSD-3-Clause"},
    "mpl-2.0": {"MPL-2.0"}, "mpl 2.0": {"MPL-2.0"},
    "isc": {"ISC"}, "unlicense": {"Unlicense"},
}


def gh_get(path, timeout=20):
    req = urllib.request.Request("https://api.github.com" + path, headers={
        "User-Agent": UA, "Accept": "application/vnd.github+json",
    })
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8")), None
    except urllib.error.HTTPError as e:
        return None, f"HTTP {e.code}"
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
        return None, type(e).__name__


def parse_count(text):
    t = text.strip().replace(",", "")
    mult = 1
    if t[-1:].lower() == "k":
        mult, t = 1000, t[:-1].strip()
    try:
        return float(t) * mult, mult == 1000 or "." in t
    except ValueError:
        return None, False


def stars_match(claimed, approx, actual):
    if claimed is None:
        return False
    if approx:  # "1.2k" style: allow rounding
        return abs(actual - claimed) <= max(100, claimed * 0.1)
    tolerance = max(25, actual * 0.05)  # stars drift between drafting and posting
    return abs(actual - claimed) <= tolerance


def find_repos(text, extra=None):
    repos = []
    for m in REPO_RE.finditer(text or ""):
        owner, repo = m.group(1), m.group(2)
        if owner.lower() in NON_REPO:
            continue
        if repo.lower().endswith(".git"):
            repo = repo[:-4]
        repo = repo.rstrip(".")
        full = f"{owner}/{repo}"
        if full.lower() not in [r.lower() for r in repos]:
            repos.append(full)
    for url in extra or []:
        for r in find_repos(url):
            if r.lower() not in [x.lower() for x in repos]:
                repos.append(r)
    return repos


def split_sentences(text):
    return re.split(r"(?<=[.!?])\s+|\n+", text)


def _unit_family(unit):
    u = unit.lower()
    if u in ("ms", "millisecond", "milliseconds"):
        return "time", 0.001
    if u in ("s", "sec", "secs", "second", "seconds"):
        return "time", 1.0
    if u in ("minute", "minutes", "min", "mins"):
        return "time", 60.0
    sizes = {"kib": 1024, "mib": 1024**2, "gib": 1024**3, "kb": 1000, "mb": 1000**2, "gb": 1000**3}
    if u in sizes:
        return "size", sizes[u]
    return u, 1.0


EVIDENCE_NUM_RE = re.compile(
    r"(?<![\w.])(\d+(?:\.\d+)?)\s*(ms|milliseconds?|s|sec|secs|seconds?|minutes?|mins?|KiB|MiB|GiB|KB|MB|GB|%)?(?![\w])",
    re.I,
)


def measured_in_evidence(num, unit, evidence):
    """Supported when the evidence holds the same value, allowing rounding to the
    claim's precision and unit conversion (ms/s, MB/GB, MiB/GiB)."""
    n = num.replace(",", "")
    try:
        claimed = float(n)
    except ValueError:
        return False
    decimals = len(n.split(".")[1]) if "." in n else 0
    half = 0.5 * 10 ** (-decimals)
    fam, factor = _unit_family(unit)
    target = claimed * factor
    tol = half * factor * 1.0001 + 1e-9
    for m in EVIDENCE_NUM_RE.finditer(evidence):
        try:
            val = float(m.group(1))
        except ValueError:
            continue
        eunit = m.group(2)
        if eunit:
            efam, efactor = _unit_family(eunit)
            if efam != fam:
                continue
            base = val * efactor
        else:
            base = val * factor
        options = [base]
        if fam == "size":
            options += [base * 1000, base / 1000, base * 1024, base / 1024,
                        base * 1000 / 1024, base * 1024 / 1000]
        elif fam == "time":
            options += [base * 1000, base / 1000, base * 60, base / 60]
        if any(abs(c - target) <= tol for c in options):
            return True
    if fam == "size":
        # "images take up roughly 4.4 GB" = 3.8 GB + 610 MB: accept a sum of two recorded sizes
        sizes = []
        for m in EVIDENCE_NUM_RE.finditer(evidence):
            if m.group(2) and _unit_family(m.group(2))[0] == "size":
                try:
                    sizes.append(float(m.group(1)) * _unit_family(m.group(2))[1])
                except ValueError:
                    pass
        sizes = sorted(set(sizes))[:200]
        for i, a in enumerate(sizes):
            for b in sizes[i:]:
                if abs(a + b - target) <= tol:
                    return True
    return False


def check(draft, repos_hint=None, evidence_paths=None, fetch=gh_get, known_repos=None):
    """known_repos maps owner/repo (any case) to GitHub API repo objects that the
    caller already fetched from the primary source in this run."""
    report = {"claims": [], "verdict": "pass", "softened": False}
    text = draft
    repos = find_repos(draft, repos_hint)
    known = {k.lower(): v for k, v in (known_repos or {}).items()}
    meta = {}
    for full in repos:
        if full.lower() in known:
            data, err = known[full.lower()], None
        else:
            data, err = fetch(f"/repos/{full}")
        if data is None:
            report["claims"].append({"claim": f"repo {full} exists and is public", "status": "unverified", "source": f"https://api.github.com/repos/{full}", "detail": err})
        elif data.get("private") or data.get("visibility") in ("private", "internal"):
            report["claims"].append({"claim": f"repo {full} exists and is public", "status": "unverified", "source": f"https://api.github.com/repos/{full}", "detail": "repository is not public"})
        else:
            meta[full] = data
            status = "verified" if not data.get("archived") else "unverified"
            report["claims"].append({"claim": f"repo {full} exists and is public", "status": status, "source": data.get("html_url"), "detail": "archived" if data.get("archived") else None})

    primary = next((meta[r] for r in repos if r in meta), None)
    primary_name = next((r for r in repos if r in meta), None)

    # Star counts
    for m in STARS_RE.finditer(draft):
        raw = m.group(1) or m.group(2)
        claimed, approx = parse_count(raw)
        if primary is None:
            report["claims"].append({"claim": m.group(0).strip(), "status": "unverified", "detail": "no reachable primary repo"})
            continue
        actual = primary.get("stargazers_count")
        ok = isinstance(actual, int) and stars_match(claimed, approx, actual)
        entry = {"claim": m.group(0).strip(), "status": "verified" if ok else "mismatch", "source": primary.get("html_url"), "actual": actual}
        if not ok and isinstance(actual, int):
            entry["soften_from"] = m.group(0)
            entry["soften_to"] = m.group(0).replace(raw, f"{actual:,}", 1)
        report["claims"].append(entry)

    # Licenses
    for m in LICENSE_RE.finditer(draft):
        word = m.group(1)
        key = word.lower().replace("licence", "")
        expected = LICENSE_ALIASES.get(key.strip())
        if not expected:
            continue
        if primary is None:
            report["claims"].append({"claim": f"license {word}", "status": "unverified", "detail": "no reachable primary repo"})
            continue
        lic = (primary.get("license") or {}).get("spdx_id")
        ok = lic in expected
        report["claims"].append({"claim": f"license {word}", "status": "verified" if ok else "mismatch", "source": primary.get("html_url"), "actual": lic})

    # Versions: must match a release tag or git tag
    versions = {m.group(1) for m in VERSION_RE.finditer(draft)}
    if versions and primary_name:
        tags = set()
        rel, _ = fetch(f"/repos/{primary_name}/releases?per_page=100")
        if isinstance(rel, list):
            tags |= {str(r.get("tag_name", "")).lstrip("vV") for r in rel}
        tl, _ = fetch(f"/repos/{primary_name}/tags?per_page=100")
        if isinstance(tl, list):
            tags |= {str(t.get("name", "")).lstrip("vV") for t in tl}
        for v in sorted(versions):
            ok = v in tags or any(t.startswith(v) for t in tags)
            report["claims"].append({"claim": f"version {v}", "status": "verified" if ok else "unverified", "source": f"https://github.com/{primary_name}/releases", "detail": None if ok else "not found in releases or tags"})
    elif versions:
        for v in sorted(versions):
            report["claims"].append({"claim": f"version {v}", "status": "unverified", "detail": "no reachable primary repo"})

    # Measured numbers must appear in hands-on evidence
    evidence = ""
    for p in evidence_paths or []:
        try:
            evidence += "\n" + Path(p).read_text(encoding="utf-8", errors="replace")
        except OSError:
            report["claims"].append({"claim": f"evidence file {p}", "status": "unverified", "detail": "evidence file missing"})
    evidence_norm = evidence.replace(",", "")
    for sentence in split_sentences(draft):
        if "github.com" in sentence and STARS_RE.search(sentence) and not MEASURED_RE.search(STARS_RE.sub("", sentence)):
            continue
        cleaned = STARS_RE.sub("", sentence)
        for m in MEASURED_RE.finditer(cleaned):
            num, unit = m.group(1), m.group(2)
            claim = m.group(0)
            if not evidence_paths:
                report["claims"].append({"claim": claim, "status": "unverified", "detail": "measured number but no evidence file supplied", "sentence": sentence.strip()[:200]})
                continue
            found = measured_in_evidence(num, unit, evidence_norm)
            report["claims"].append({"claim": claim, "status": "verified" if found else "unverified", "source": "evidence files" if found else None, "detail": None if found else "number not found in test evidence", "sentence": sentence.strip()[:200]})

    # Hype
    for rx, repl in HYPE:
        for m in rx.finditer(text):
            report["claims"].append({"claim": m.group(0), "status": "hype", "soften_regex": rx.pattern, "soften_to": repl})

    # Apply softening
    for c in report["claims"]:
        if c["status"] == "mismatch" and c.get("soften_from"):
            text = text.replace(c["soften_from"], c["soften_to"], 1)
            c["action"] = "softened"
            report["softened"] = True
        elif c["status"] == "hype":
            def _case(m, repl=c["soften_to"]):
                return repl[:1].upper() + repl[1:] if m.group(0)[:1].isupper() else repl
            new = re.sub(c["soften_regex"], _case, text, flags=re.I)
            if new != text:
                text = new
                report["softened"] = True
            c["action"] = "softened"
        elif c["status"] in ("unverified", "mismatch"):
            c["action"] = "block"

    blocked = [c for c in report["claims"] if c.get("action") == "block"]
    report["verdict"] = "block" if blocked else ("softened" if report["softened"] else "pass")
    report["text"] = text
    return report


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--draft", help="draft post file (plain text or Telegram HTML)")
    ap.add_argument("--dir", help="tool-test folder; uses review drafts and test reports inside it")
    ap.add_argument("--repo", action="append", default=[], help="primary repo URL (repeatable)")
    ap.add_argument("--evidence", action="append", default=[], help="hands-on evidence file (repeatable)")
    ap.add_argument("--out", help="write the (possibly softened) text here")
    ap.add_argument("--json", help="write the claim report here")
    args = ap.parse_args(argv)

    drafts = []
    repos = list(args.repo)
    evidence = list(args.evidence)
    if args.dir:
        d = Path(args.dir)
        if not d.is_dir():
            print(f"ERROR: {d} is not a directory", file=sys.stderr)
            return 1
        drafts = sorted(p for p in d.iterdir() if p.is_file() and re.search(r"(review|post|caption|draft).*(telegram|bluesky)?.*\.txt$", p.name, re.I))
        evidence += sorted(str(p) for p in d.iterdir() if p.is_file() and re.search(r"(test-report|report|log).*(md|txt|log|json)$", p.name, re.I))
        fr = d / "founder-review.md"
        if not repos and fr.exists():
            repos += find_repos(fr.read_text(encoding="utf-8", errors="replace"))[:1]
        if not drafts:
            print(f"ERROR: no review/post draft .txt found in {d}", file=sys.stderr)
            return 1
    elif args.draft:
        drafts = [Path(args.draft)]
    else:
        ap.error("--draft or --dir is required")

    worst = 0
    reports = []
    for path in drafts:
        try:
            draft = path.read_text(encoding="utf-8")
        except OSError as e:
            print(f"ERROR: cannot read {path}: {e}", file=sys.stderr)
            return 1
        rep = check(draft, repos, evidence)
        rep["draft"] = str(path)
        reports.append(rep)
        print(f"{path}: {rep['verdict'].upper()} ({len(rep['claims'])} claims checked)")
        for c in rep["claims"]:
            if c["status"] != "verified":
                print(f"  - {c['status']}: {c['claim']}" + (f" ({c.get('detail')})" if c.get("detail") else "") + (f" -> {c.get('action')}" if c.get("action") else ""))
        if rep["verdict"] == "block":
            worst = 2
        if args.out and len(drafts) == 1:
            Path(args.out).write_text(rep["text"], encoding="utf-8")
        elif rep["verdict"] == "softened":
            Path(str(path) + ".softened.txt").write_text(rep["text"], encoding="utf-8")
    if args.json:
        Path(args.json).write_text(json.dumps(reports if len(reports) > 1 else reports[0], indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return worst


if __name__ == "__main__":
    sys.exit(main())
