# Inbox digest: unread mail from the last day + your next 7 days of calendar,
# in ONE run_code call instead of ~20 separate tool calls.
# Targets workspace-mcp configured as a server named "google".
# Claude reads the compact digest it prints, summarizes it, and proposes events.
import re
from datetime import datetime, timedelta, timezone

ME = "you@gmail.com"          # your Google address
QUERY = "is:unread in:inbox newer_than:1d"
MAX_MAIL = 40
BODY_CHARS = 300

found = google__search_gmail_messages(query=QUERY, user_google_email=ME, page_size=MAX_MAIL)
ids = re.findall(r"Message ID:\s*(\S+)", found)

now = datetime.now(timezone.utc)
chunks = [ids[i:i + 20] for i in range(0, len(ids), 20)]
calls = [(google__get_gmail_messages_content_batch, {"message_ids": c, "user_google_email": ME, "format": "full"})
         for c in chunks]
calls.append((google__get_events, {"user_google_email": ME,
                                   "time_min": now.isoformat(),
                                   "time_max": (now + timedelta(days=7)).isoformat()}))
*mail_batches, events = parallel(calls)

print(f"UNREAD ({len(ids)}):")
for batch in mail_batches:
    if isinstance(batch, Exception):
        print("  [batch failed]", batch)
        continue
    for block in re.split(r"(?=Message ID:)", batch):
        if "Message ID:" not in block:
            continue
        subj = re.search(r"Subject:\s*(.*)", block)
        frm = re.search(r"From:\s*(.*)", block)
        body = block.split("--- BODY ---", 1)[-1] if "--- BODY ---" in block else ""
        body = " ".join(body.split()).removesuffix("---").strip()[:BODY_CHARS]
        print(f"- {frm.group(1).strip() if frm else '?'} | {subj.group(1).strip() if subj else '?'}\n    {body}")

print("\nCALENDAR (next 7 days):")
print(events if not isinstance(events, Exception) else f"  [failed] {events}")
