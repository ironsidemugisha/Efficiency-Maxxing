"""Connects to the downstream MCP servers and routes tool calls to them.

Each server runs in its own long-lived task so its transport context is
entered and exited in the same task (required by anyio).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field

from mcp import ClientSession, StdioServerParameters
from mcp.shared.exceptions import McpError
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client

log = logging.getLogger("maxx")
CONNECT_TIMEOUT = 90


class ToolCallError(Exception):
    pass


@dataclass
class ToolInfo:
    pyname: str
    server: str
    name: str
    description: str
    schema: dict
    annotations: dict = field(default_factory=dict)


@dataclass
class ServerState:
    name: str
    spec: dict
    session: ClientSession | None = None
    error: str | None = None
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None


def pyident(s: str) -> str:
    s = re.sub(r"\W", "_", s)
    return ("_" + s) if s[:1].isdigit() else s


class Hub:
    def __init__(self, servers: dict[str, dict]):
        self.servers = {n: ServerState(n, s) for n, s in servers.items()}
        self.tools: dict[str, ToolInfo] = {}
        self._started = False

    # ------------------------------------------------------------ lifecycle
    def start(self):
        if self._started:
            return
        self._started = True
        for st in self.servers.values():
            st.task = asyncio.create_task(self._run(st))

    async def ready(self):
        self.start()
        await asyncio.gather(*(asyncio.wait_for(st.ready.wait(), CONNECT_TIMEOUT + 5)
                               for st in self.servers.values()), return_exceptions=True)

    async def aclose(self):
        for st in self.servers.values():
            st.stop.set()
        tasks = [st.task for st in self.servers.values() if st.task]
        if tasks:
            await asyncio.wait(tasks, timeout=10)

    def _transport(self, spec):
        if spec.get("url"):
            return streamablehttp_client(spec["url"], headers=spec.get("headers") or None)
        params = StdioServerParameters(command=spec["command"], args=spec.get("args", []),
                                       env=spec.get("env"), cwd=spec.get("cwd"))
        return stdio_client(params)

    async def _run(self, st: ServerState):
        try:
            if st.spec.get("_missing_env"):
                raise RuntimeError("missing environment variables: " + ", ".join(st.spec["_missing_env"]))
            async with self._transport(st.spec) as streams:
                read, write = streams[0], streams[1]
                async with ClientSession(read, write) as session:
                    await asyncio.wait_for(session.initialize(), CONNECT_TIMEOUT)
                    listed, cursor = [], None
                    while True:
                        res = await session.list_tools(cursor) if cursor else await session.list_tools()
                        listed += res.tools
                        cursor = getattr(res, "nextCursor", None)
                        if not cursor:
                            break
                    for t in listed:
                        py = pyident(f"{st.name}__{t.name}")
                        ann = t.annotations.model_dump(exclude_none=True) if getattr(t, "annotations", None) else {}
                        self.tools[py] = ToolInfo(py, st.name, t.name, t.description or "",
                                                  t.inputSchema or {"type": "object", "properties": {}}, ann)
                    st.session = session
                    st.ready.set()
                    log.info("connected %s (%d tools)", st.name, len(listed))
                    await st.stop.wait()
        except BaseException as e:  # noqa: BLE001 - report any startup failure per server
            if not isinstance(e, asyncio.CancelledError):
                st.error = f"{type(e).__name__}: {e}"[:500]
                log.warning("server %s failed: %s", st.name, st.error)
        finally:
            st.session = None
            st.ready.set()

    # ------------------------------------------------------------ calls
    def status(self) -> dict[str, str]:
        out = {}
        for n, st in self.servers.items():
            if st.session:
                out[n] = f"ok ({sum(1 for t in self.tools.values() if t.server == n)} tools)"
            else:
                out[n] = f"error: {st.error}" if st.error else "connecting"
        return out

    async def restart(self, name: str):
        """Reconnect one server (after its process died or its connection dropped)."""
        st = self.servers[name]
        st.stop.set()
        if st.task:
            await asyncio.wait([st.task], timeout=10)
        for k in [k for k, t in self.tools.items() if t.server == name]:
            del self.tools[k]
        fresh = ServerState(name, st.spec)
        self.servers[name] = fresh
        fresh.task = asyncio.create_task(self._run(fresh))
        await asyncio.wait_for(fresh.ready.wait(), CONNECT_TIMEOUT + 5)

    async def call(self, pyname: str, args: dict):
        info = self.tools.get(pyname)
        if not info:
            raise ToolCallError(f"unknown tool {pyname!r}. Run maxx_tools() to see what exists.")
        st = self.servers[info.server]
        if not st.session:
            raise ToolCallError(f"[server down] {info.server!r} is not connected ({st.error}). "
                                f"Run `maxx check` in a terminal to see why.")
        try:
            res = await st.session.call_tool(info.name, args)
        except McpError as e:
            if "connection closed" not in str(e).lower():
                raise ToolCallError(_explain(info, str(e))) from None
            # The server died mid-call. Don't retry it (the call may have had side
            # effects); restart the server so the next call works.
            log.warning("%s: died during %s, restarting", info.server, info.name)
            try:
                await self.restart(info.server)
            except Exception:  # noqa: BLE001
                pass
            raise ToolCallError(f"[server crashed] {info.server!r} died during {info.name} and was "
                                f"restarted. Check whether the call took effect before retrying.") from None
        except Exception as e:  # noqa: BLE001 - connection dropped: reconnect once and retry
            log.warning("%s: connection lost (%s), reconnecting", info.server, type(e).__name__)
            try:
                await self.restart(info.server)
                st = self.servers[info.server]
                if not st.session:
                    raise RuntimeError(st.error or "reconnect failed")
                res = await st.session.call_tool(info.name, args)
            except Exception as e2:  # noqa: BLE001
                raise ToolCallError(f"[server down] {info.server!r} crashed and could not be restarted "
                                    f"({type(e2).__name__}: {e2}). Run `maxx check`.") from None
        texts = []
        for c in res.content:
            if getattr(c, "type", "") == "text":
                texts.append(c.text)
            else:
                texts.append(f"<{getattr(c, 'type', 'content')} omitted>")
        text = "\n".join(texts)
        if res.isError:
            raise ToolCallError(_explain(info, text[:4000] or "tool returned an error"))
        sc = res.structuredContent
        if sc is not None:
            return sc["result"] if set(sc) == {"result"} else sc
        try:
            return json.loads(text)
        except (ValueError, TypeError):
            pass
        if len(texts) > 1:  # some servers send a list as one text item per element
            try:
                return [json.loads(t) for t in texts]
            except (ValueError, TypeError):
                pass
        return text


_AUTH = re.compile(r"\b(401|403|unauthori[sz]ed|forbidden|invalid[_ ]grant|token (has )?expired|"
                   r"expired token|re-?authenticat|authori[sz]ation required|sign[ -]?in|oauth|"
                   r"credentials?|permission denied|access denied|api key)\b", re.I)
_RATE = re.compile(r"\b(429|rate ?limit|quota|too many requests)\b", re.I)


def _explain(info: ToolInfo, msg: str) -> str:
    """Prefix a tool error with what kind of failure it is and what to do."""
    if _AUTH.search(msg):
        tag = (f"[auth] {info.server!r} needs you to sign in again or fix its credentials. "
               f"If the message has a sign-in link, open it, then rerun.")
    elif _RATE.search(msg):
        tag = f"[rate limit] {info.server!r} is throttling requests. Wait a minute or make fewer calls."
    else:
        tag = f"[tool error] {info.server}.{info.name}"
    return f"{tag}\n{msg}"
