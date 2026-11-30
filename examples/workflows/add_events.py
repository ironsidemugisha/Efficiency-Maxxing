# Create several calendar events in one call, skipping ones already on the calendar.
# Claude fills EVENTS from the inbox digest, then runs this with run_code.
ME = "you@gmail.com"
TZ_OFFSET = "-05:00"   # your UTC offset
EVENTS = [
    # (summary, start "YYYY-MM-DDTHH:MM", end, description)
    ("Q4 planning sync with Dana", "2026-12-01T10:00", "2026-12-01T10:45", "From Dana's email"),
]

if not EVENTS:
    raise SystemExit(print("nothing to add"))

existing = google__get_events(user_google_email=ME, time_min=EVENTS[0][1] + ":00" + TZ_OFFSET, max_results=100)
todo = [e for e in EVENTS if e[0] not in existing]
results = parallel([
    (google__manage_event, {"user_google_email": ME, "action": "create", "summary": s,
                            "start_time": a + ":00" + TZ_OFFSET, "end_time": b + ":00" + TZ_OFFSET,
                            "description": d})
    for s, a, b, d in todo
])
for (s, *_), r in zip(todo, results):
    print(("FAILED " if isinstance(r, Exception) else "created ") + s)
for e in EVENTS:
    if e not in todo:
        print("skipped (already on calendar) " + e[0])
