# Job hunt: find PM roles, tailor your resume to each, draft outreach. DRAFTS ONLY, never sends.
#
# Setup (once):  maxx brain add resume ~/resume.md        (your resume, plain text or markdown)
# Save + run:    maxx save job-hunt examples/workflows/job_hunt.py && maxx run job-hunt
# Read drafts:   maxx brain search job-hunt      (or ask Claude: "show my job-hunt drafts")
#
# Sources are public job-board APIs read through web__fetch_json: the Greenhouse / Lever company
# boards you list below. Greenhouse boards are listed without descriptions (big boards are several
# MB with them), titles are filtered first, then only the matching postings are fetched in full.
# Tailoring and outreach use ai__write (Haiku, about $0.002 per job) when ANTHROPIC_API_KEY is
# set; without a key you still get matched keywords, resume bullets to lead with, and a template note.
# Nothing here sends anything: the only write is saving drafts to your local brain.
import re

TITLE_RE = r"\bproduct (manager|management|lead|owner)\b|\b(senior |group |principal |staff |lead )?pm\b"
TITLE_SKIP = ["intern", "marketing manager", "project manager", "director", "vp "]
GREENHOUSE = ["figma", "airtable", "anthropic", "stripe", "airbnb"]   # boards.greenhouse.io/<name>
LEVER = ["spotify"]                                                  # jobs.lever.co/<name>
MAX_JOBS = 8
LOCATION_OK = ["remote", "united states", "us", "usa", "new york", "san francisco", "anywhere"]

resume = brain__get_note(title="resume")["body"]
have_ai = "ai__write" in globals()

# ---- 1. find roles: every source in parallel -------------------------------------------
calls = [(web__fetch_json, {"url": f"https://boards-api.greenhouse.io/v1/boards/{c}/jobs"}) for c in GREENHOUSE]
calls += [(web__fetch_json, {"url": f"https://api.lever.co/v0/postings/{c}?mode=json"}) for c in LEVER]
results = parallel(calls)


def strip_html(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    for a, b in (("&amp;", "&"), ("&nbsp;", " "), ("&lt;", "<"), ("&gt;", ">"), ("&#39;", "'"), ("&quot;", '"')):
        s = s.replace(a, b)
    return re.sub(r"\s+", " ", s).strip()


jobs, failed = [], []
for (fn, kw), res in zip(calls, results):
    if isinstance(res, ToolError):
        src = kw["url"].split("/boards/")[-1].split("/postings/")[-1].split("/")[0].split("?")[0]
        why = str(res).split(" failed: ", 1)[-1].replace("[tool error] web.fetch_json", "").strip()
        failed.append(f"{src} ({' '.join(why.split())[:80]})")
        continue
    data = res["data"]
    if "greenhouse" in kw["url"]:
        company = kw["url"].split("/boards/")[1].split("/")[0]
        for j in data.get("jobs", []):
            jobs.append({"title": j["title"], "company": company.title(), "url": j["absolute_url"],
                         "location": (j.get("location") or {}).get("name", ""), "text": "",
                         "detail": f"https://boards-api.greenhouse.io/v1/boards/{company}/jobs/{j['id']}"})
    else:
        company = kw["url"].split("/postings/")[1].split("?")[0]
        for j in data if isinstance(data, list) else []:
            jobs.append({"title": j["text"], "company": company.title(), "url": j["hostedUrl"],
                         "location": (j.get("categories") or {}).get("location", ""),
                         "text": strip_html(j.get("descriptionPlain") or j.get("description"))})


def fits(j):
    t = j["title"].lower()
    loc = j["location"].lower()
    return (re.search(TITLE_RE, t) and not any(w in t for w in TITLE_SKIP)
            and (not loc or any(w in loc for w in LOCATION_OK)))


seen, picked = set(), []
for j in jobs:
    key = (j["company"].lower(), j["title"].lower())
    if fits(j) and key not in seen:
        seen.add(key)
        picked.append(j)

# Greenhouse lists come without descriptions: fetch just the matched postings, in parallel.
need = [j for j in picked if j.get("detail")]
for j, res in zip(need, parallel([(web__fetch_json, {"url": j["detail"]}) for j in need])):
    if not isinstance(res, ToolError):
        j["text"] = strip_html(res["data"].get("content"))

# ---- 2. rank by overlap with the resume (cheap, no model) -------------------------------
STOP = set("the and for with you our are will that this from your have who into their about what can all "
           "work team teams product products manager role experience across using use new help build".split())


def words(s):
    return {w for w in re.findall(r"[a-z][a-z+#.-]{2,}", s.lower()) if w not in STOP}


rw = words(resume)
for j in picked:
    jw = words(j["text"])
    j["match"] = sorted(jw & rw, key=len, reverse=True)[:12]
    j["gaps"] = sorted(jw - rw, key=lambda w: -j["text"].lower().count(w))[:6]
    j["score"] = len(jw & rw) / (len(jw) ** 0.5 or 1)
picked.sort(key=lambda j: -j["score"])
picked = picked[:MAX_JOBS]

bullets = [l.strip(" -*•\t") for l in resume.splitlines() if l.strip().startswith(("-", "*", "•"))]


def best_bullets(j, n=4):
    jw = set(j["match"]) | words(j["title"])
    return sorted(bullets, key=lambda b: -len(words(b) & jw))[:n]


# ---- 3. tailor + outreach: one ai__write call per job, all in parallel -------------------
SYSTEM = ("You help a product manager apply for jobs. Be specific and truthful: only use facts from the "
          "resume, never invent experience, numbers or employers. Plain text, no markdown headings.")


def prompt(j):
    return (f"RESUME:\n{resume[:6000]}\n\nJOB: {j['title']} at {j['company']} ({j['location']})\n"
            f"{j['text'][:5000]}\n\nWrite, separated by a line '=====':\n"
            "1) TAILORED RESUME: a 2-sentence summary for the top of the resume aimed at this job, then the "
            "5 most relevant resume bullets rewritten to mirror the job's language (same facts).\n"
            "2) OUTREACH: a LinkedIn/email note to the hiring manager, under 110 words, one concrete reason "
            "I fit, ending with a soft ask for a 15-minute chat. No subject line, no placeholders except [Name].")


def split_reply(text):
    """Models sometimes echo the instructions, drop the '=====' line or add their own, so find the
    TAILORED RESUME / OUTREACH headings first and fall back to the '=====' blocks."""
    head = r"(?im)^[ \t*#]*(?:\d\)\s*)?\**%s\**:?[ \t]*"
    out = list(re.finditer(head % "OUTREACH", text))
    if out:
        before, outreach = text[:out[-1].start()], text[out[-1].end():]
        tail = list(re.finditer(head % "TAILORED RESUME", before))
        tailored = before[tail[-1].end():] if tail else before
    else:
        blocks = [b for b in re.split(r"(?m)^\s*=====+\s*$", text) if b.strip()]
        tailored, outreach = (blocks[-2], blocks[-1]) if len(blocks) > 1 else (text, "")
    clean = lambda t: re.sub(r"(?m)^\s*=====+\s*$", "", t).strip()  # noqa: E731
    return clean(tailored), clean(outreach)


drafts = []
if have_ai and picked:
    outs = parallel([(ai__write, {"prompt": prompt(j), "system": SYSTEM, "max_tokens": 2500}) for j in picked])
else:
    outs = [None] * len(picked)
for j, o in zip(picked, outs):
    if o is not None and not isinstance(o, ToolError):
        tailored, outreach = split_reply(o["text"])
    else:
        lead = "; ".join(best_bullets(j, 2)) or "my recent product work"
        tailored = ("Lead with these resume bullets:\n- " + "\n- ".join(best_bullets(j)) +
                    f"\nMirror these words from the posting: {', '.join(j['match'][:8])}" +
                    (f"\nAddress if you can: {', '.join(j['gaps'])}" if j["gaps"] else ""))
        outreach = (f"Hi [Name], I saw the {j['title']} role at {j['company']}. {lead}. "
                    f"I'd love 15 minutes to hear what the team is focused on and share how I could help. Thanks!")
    drafts.append({"j": j, "tailored": tailored.strip(), "outreach": outreach.strip()})

# ---- 4. save drafts to the brain (local only; nothing is sent) --------------------------
if drafts:
    parallel([(brain__remember, {
        "title": f"job-hunt: {d['j']['company']} - {d['j']['title']}",
        "body": (f"{d['j']['url']}\nLocation: {d['j']['location']}\nMatch: {', '.join(d['j']['match'][:10])}\n\n"
                 f"TAILORED RESUME\n{d['tailored']}\n\nOUTREACH DRAFT (not sent)\n{d['outreach']}"),
        "tags": ["job-hunt", "draft"], "replace": True}) for d in drafts])

# ---- 5. report -----------------------------------------------------------------------
print(f"Job hunt: {len(jobs)} postings scanned, {len(seen)} PM roles matched, top {len(drafts)} drafted"
      + (" with AI" if have_ai else " (no API key: keyword tailoring + template note)") + ".")
if failed:
    print("Sources that failed (skipped): " + ", ".join(failed))
for i, d in enumerate(drafts, 1):
    j = d["j"]
    print(f"\n{i}. {j['title']} - {j['company']} ({j['location'] or 'n/a'})\n   {j['url']}"
          f"\n   matches: {', '.join(j['match'][:6])}\n   outreach: {d['outreach'][:220]}")
if drafts:
    print("\nFull tailored resumes + drafts saved to your brain (tag job-hunt). Nothing was sent.")
