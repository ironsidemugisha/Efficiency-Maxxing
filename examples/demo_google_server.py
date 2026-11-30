"""A fake Gmail + Calendar MCP server for trying code-mode-mcp without a Google
account. Tool names, arguments and text output mimic workspace-mcp
(https://github.com/taylorwilsdon/google_workspace_mcp), so the example
workflows run unchanged against the real thing.

Run directly:  python examples/demo_google_server.py   (stdio MCP server)
"""
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("demo-google", log_level="WARNING")

INBOX = [
    ("m1", "t1", "Dana Lee <dana@acme.com>", "Q4 planning sync", "Can we meet Tuesday Dec 1 at 10:00 for 45 minutes to go over Q4 numbers? Zoom link to follow."),
    ("m2", "t2", "Netflix <info@netflix.com>", "New arrivals this week", "Check out what's new on Netflix this week."),
    ("m3", "t3", "Dr. Patel's Office <frontdesk@patelclinic.com>", "Appointment confirmation", "This confirms your dental cleaning on Thursday Dec 3 at 15:30. Reply C to confirm."),
    ("m4", "t4", "GitHub <noreply@github.com>", "[repo] CI failed on main", "Build #418 failed: 2 tests failing in test_api.py."),
    ("m5", "t5", "Mom <mom@example.com>", "Sunday dinner", "Dinner at ours this Sunday Dec 6, 18:00? Bring dessert."),
]
EVENTS = [{"id": "e1", "summary": "Gym", "start": "2026-11-30T07:00:00", "end": "2026-11-30T08:00:00"}]


@mcp.tool()
def search_gmail_messages(query: str, user_google_email: str, page_size: int = 10,
                          include_headers: bool = False) -> str:
    """Searches messages in a user's Gmail account based on a query. Returns Message IDs and Thread IDs."""
    msgs = INBOX[:page_size]
    lines = [f"Found {len(msgs)} messages matching '{query}':", ""]
    for i, (mid, tid, frm, subj, _) in enumerate(msgs, 1):
        lines.append(f"  {i}. Message ID: {mid}")
        if include_headers:
            lines += [f"     Subject: {subj}", f"     From: {frm}"]
        lines += [f"     Thread ID: {tid}", f"     URL: https://mail.google.com/mail/u/0/#all/{mid}", ""]
    return "\n".join(lines)


@mcp.tool()
def get_gmail_messages_content_batch(message_ids: list[str], user_google_email: str,
                                     format: str = "full") -> str:
    """Retrieves the content of multiple Gmail messages in a single batch request."""
    by_id = {m[0]: m for m in INBOX}
    out = [f"Retrieved {len(message_ids)} messages:", ""]
    for mid in message_ids:
        if mid not in by_id:
            out.append(f"Message ID: {mid}\nError: not found\n")
            continue
        _, tid, frm, subj, body = by_id[mid]
        out.append(f"Message ID: {mid}\nSubject: {subj}\nFrom: {frm}\nDate: Sun, 29 Nov 2026\n"
                   f"\n--- BODY ---\n{body}\n\n---\n")
    return "\n".join(out)


@mcp.tool()
def get_events(user_google_email: str, calendar_id: str = "primary", time_min: str | None = None,
               time_max: str | None = None, max_results: int = 25) -> str:
    """Retrieves events from a specified Google Calendar within a time range."""
    lines = [f"Successfully retrieved {len(EVENTS)} events from calendar '{calendar_id}':"]
    for e in EVENTS:
        lines.append(f'- "{e["summary"]}" (Starts: {e["start"]}, Ends: {e["end"]}) ID: {e["id"]}')
    return "\n".join(lines)


@mcp.tool()
def manage_event(user_google_email: str, action: str, summary: str | None = None,
                 start_time: str | None = None, end_time: str | None = None,
                 event_id: str | None = None, description: str | None = None,
                 location: str | None = None, calendar_id: str = "primary") -> str:
    """Create, update or delete a calendar event. action is one of create, update, delete."""
    if action != "create":
        return f"Event {event_id} {action}d."
    if not (summary and start_time and end_time):
        raise ValueError("create needs summary, start_time and end_time")
    eid = f"e{len(EVENTS) + 1}"
    EVENTS.append({"id": eid, "summary": summary, "start": start_time, "end": end_time})
    return f"Successfully created event '{summary}' (ID: {eid}) Link: https://calendar.google.com/event?eid={eid}"


if __name__ == "__main__":
    mcp.run("stdio")
