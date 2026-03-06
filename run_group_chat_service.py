#!/usr/bin/env python3
"""
Agent Group Chat — Service Runner & Interactive CLI

Starts the group chat service and optionally registers agents, creates
a room, and drops you into an interactive CLI for testing and monitoring.

The service itself is agent-agnostic — any MCP client (Claude Code, Cursor,
Codex, or custom agents) can connect and participate via the MCP tools or
REST API.

Usage:
    python run_group_chat_service.py                        # start server only
    python run_group_chat_service.py --interactive          # start server + CLI
    python run_group_chat_service.py --port 9000            # custom port
    python run_group_chat_service.py --interactive \\
        --agents architect reviewer tester --room api-design
    python run_group_chat_service.py --interactive \\
        --task-file session.json                            # load from file
"""

import argparse
import asyncio
import json
import signal
import sys
import textwrap
import time
from datetime import datetime

import httpx
import uvicorn


# ---------------------------------------------------------------------------
# Colors (basic ANSI, works in most terminals)
# ---------------------------------------------------------------------------

class C:
    RESET   = "\033[0m"
    BOLD    = "\033[1m"
    DIM     = "\033[2m"
    RED     = "\033[91m"
    GREEN   = "\033[92m"
    YELLOW  = "\033[93m"
    BLUE    = "\033[94m"
    MAGENTA = "\033[95m"
    CYAN    = "\033[96m"

AGENT_COLORS = [C.CYAN, C.MAGENTA, C.YELLOW, C.GREEN, C.BLUE, C.RED]


def col(agent: str, agents: list[str]) -> str:
    """Get a consistent color for an agent name."""
    try:
        idx = agents.index(agent)
    except ValueError:
        idx = hash(agent)
    return AGENT_COLORS[idx % len(AGENT_COLORS)]


# ---------------------------------------------------------------------------
# Message formatting
# ---------------------------------------------------------------------------

TYPE_BADGES = {
    "statement": "",
    "proposal":  f"{C.GREEN}[PROPOSAL]{C.RESET} ",
    "objection": f"{C.RED}[OBJECTION]{C.RESET} ",
    "consensus": f"{C.CYAN}[CONSENSUS]{C.RESET} ",
    "question":  f"{C.YELLOW}[QUESTION]{C.RESET} ",
    "answer":    f"{C.BLUE}[ANSWER]{C.RESET} ",
}


def fmt_msg(msg: dict, agents: list[str], width: int = 80) -> str:
    """Format a single message for terminal display."""
    sender = msg["sender"]
    c = col(sender, agents)
    badge = TYPE_BADGES.get(msg.get("message_type", "statement"), "")
    reply = ""
    if msg.get("reply_to"):
        reply = f" {C.DIM}(reply to #{msg['reply_to']}){C.RESET}"

    ts = msg.get("created_at", "")
    if ts:
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            ts = dt.strftime("%H:%M:%S")
        except Exception:
            ts = ts[:19]

    reactions = ""
    for r in msg.get("reactions", []):
        reactions += f"  {r['emoji']} ×{r['count']}"

    header = f"{C.DIM}#{msg['id']} {ts}{C.RESET} {c}{C.BOLD}{sender}{C.RESET}{reply}"
    body = textwrap.fill(msg["content"], width=width, initial_indent="  ", subsequent_indent="  ")

    lines = [header, f"  {badge}{body.strip()}" if badge else body]
    if reactions:
        lines.append(f"  {C.DIM}{reactions.strip()}{C.RESET}")
    return "\n".join(lines)


def print_messages(messages: list[dict], agents: list[str]):
    """Print a batch of messages."""
    for msg in messages:
        print(fmt_msg(msg, agents))
        print()


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

BASE = ""


async def api(method: str, path: str, body: dict | None = None, params: dict | None = None) -> dict | list | None:
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.request(method, f"{BASE}{path}", json=body, params=params)
        if resp.status_code == 204:
            return None
        resp.raise_for_status()
        return resp.json()


# ---------------------------------------------------------------------------
# Setup helpers
# ---------------------------------------------------------------------------

async def setup(agents: list[str], room: str, topic: str | None, tasks: list[dict] | None = None) -> None:
    """Register agents, create the room, and optionally create tasks."""
    for name in agents:
        role = None
        # If we have a task for this agent, use its goal as the role
        if tasks:
            for t in tasks:
                if t.get("agent") == name:
                    role = t.get("goal", "")[:200]
                    break
        try:
            await api("POST", "/agents", {"name": name, "role": role})
        except httpx.HTTPStatusError as e:
            if e.response.status_code != 409:
                raise

    try:
        room_body = {"name": room}
        if topic:
            room_body["topic"] = topic
        await api("POST", "/rooms", room_body)
    except httpx.HTTPStatusError as e:
        if e.response.status_code != 409:
            raise

    if tasks:
        for task in tasks:
            # Ensure room is set
            if "room" not in task:
                task["room"] = room
            try:
                await api("POST", "/tasks", task)
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 404:
                    print(f"{C.RED}Cannot create task for '{task.get('agent')}': agent not registered{C.RESET}")
                else:
                    raise


# ---------------------------------------------------------------------------
# Interactive CLI
# ---------------------------------------------------------------------------

HELP_TEXT = f"""
{C.BOLD}Available commands:{C.RESET}

  {C.GREEN}<agent> <message>{C.RESET}
      Post as agent. Example: {C.DIM}alice I propose we use REST{C.RESET}

  {C.GREEN}<agent> :<type> <message>{C.RESET}
      Post with message type. Types: proposal, objection, consensus, question, answer
      Example: {C.DIM}alice :proposal We should use REST for its cacheability{C.RESET}

  {C.GREEN}<agent> @<id> <message>{C.RESET}
      Reply to message #id.
      Example: {C.DIM}bob @1 I disagree, GraphQL is better here{C.RESET}

  {C.GREEN}<agent> +<emoji> <message_id>{C.RESET}
      React to a message.
      Example: {C.DIM}bob +👎 1{C.RESET}

  {C.GREEN}/poll [since_id]{C.RESET}          — Poll for new messages
  {C.GREEN}/room{C.RESET}                     — Show room info
  {C.GREEN}/agents{C.RESET}                   — List agents
  {C.GREEN}/tasks [agent]{C.RESET}            — Show tasks (all, or for a specific agent)
  {C.GREEN}/task <agent> <goal>{C.RESET}      — Create a task for an agent (uses current room)
  {C.GREEN}/transcript{C.RESET}               — Show full transcript
  {C.GREEN}/clear{C.RESET}                    — Clear screen
  {C.GREEN}/help{C.RESET}                     — Show this help
  {C.GREEN}/quit{C.RESET}                     — Exit
"""


async def interactive(agents: list[str], room: str):
    """Main interactive loop."""
    last_id = 0

    print(f"\n{C.BOLD}Agent Group Chat — Interactive Mode{C.RESET}")
    print(f"Room: {C.CYAN}{room}{C.RESET}", end="")
    if agents:
        print(f"  |  Agents: {', '.join(C.BOLD + a + C.RESET for a in agents)}")
    else:
        print(f"  |  No agents pre-registered (type {C.GREEN}<name> <message>{C.RESET} to auto-register)")
    print(f"Type {C.GREEN}/help{C.RESET} for commands.\n")

    while True:
        try:
            line = await asyncio.get_event_loop().run_in_executor(
                None, lambda: input(f"{C.DIM}>{C.RESET} ")
            )
        except (EOFError, KeyboardInterrupt):
            print(f"\n{C.DIM}Bye!{C.RESET}")
            break

        line = line.strip()
        if not line:
            continue

        # --- Slash commands ---
        if line.startswith("/"):
            cmd = line.split()[0].lower()
            args = line.split()[1:]

            if cmd == "/quit" or cmd == "/exit":
                print(f"{C.DIM}Bye!{C.RESET}")
                break

            elif cmd == "/help":
                print(HELP_TEXT)

            elif cmd == "/clear":
                print("\033[2J\033[H", end="")

            elif cmd == "/poll":
                since = int(args[0]) if args else last_id
                data = await api("GET", f"/rooms/{room}/poll", params={"since": since, "limit": 50})
                msgs = data.get("messages", [])
                if msgs:
                    print_messages(msgs, agents)
                    last_id = msgs[-1]["id"]
                    print(f"{C.DIM}({len(msgs)} messages, last_id={last_id}){C.RESET}")
                else:
                    print(f"{C.DIM}No new messages since #{since}{C.RESET}")

            elif cmd == "/transcript":
                data = await api("GET", f"/rooms/{room}/poll", params={"since": 0, "limit": 500})
                msgs = data.get("messages", [])
                if msgs:
                    print(f"\n{C.BOLD}=== Transcript: {room} ({len(msgs)} messages) ==={C.RESET}\n")
                    print_messages(msgs, agents)
                else:
                    print(f"{C.DIM}Room is empty{C.RESET}")

            elif cmd == "/room":
                info = await api("GET", f"/rooms/{room}")
                print(f"\n{C.BOLD}Room:{C.RESET} {info['room']['name']}")
                print(f"{C.BOLD}Topic:{C.RESET} {info['room'].get('topic', '—')}")
                print(f"{C.BOLD}Messages:{C.RESET} {info['message_count']}")
                members = [m["name"] for m in info.get("members", [])]
                print(f"{C.BOLD}Members:{C.RESET} {', '.join(members) if members else '—'}")
                for r in info.get("receipts", []):
                    print(f"  {r['agent']} read up to #{r['last_read']}")
                print()

            elif cmd == "/agents":
                data = await api("GET", "/agents")
                for a in data:
                    print(f"  {C.BOLD}{a['name']}{C.RESET} — {a.get('role', '—')}")
                print()

            elif cmd == "/tasks":
                if args:
                    # /tasks <agent_name>
                    data = await api("GET", f"/tasks/{args[0]}")
                else:
                    data = await api("GET", "/tasks")
                if not data:
                    print(f"{C.DIM}No tasks found{C.RESET}")
                else:
                    for t in data:
                        status_col = {
                            "pending": C.YELLOW, "active": C.GREEN,
                            "completed": C.DIM, "cancelled": C.RED,
                        }.get(t["status"], C.RESET)
                        print(f"  {C.BOLD}#{t['id']}{C.RESET} {C.CYAN}{t['agent']}{C.RESET} "
                              f"{status_col}[{t['status']}]{C.RESET} → room:{t['room']}")
                        print(f"    {C.BOLD}Goal:{C.RESET} {t['goal']}")
                        if t.get("instructions"):
                            instr = textwrap.shorten(t["instructions"], width=80, placeholder="...")
                            print(f"    {C.BOLD}Instructions:{C.RESET} {instr}")
                        if t.get("context"):
                            ctx = textwrap.shorten(t["context"], width=80, placeholder="...")
                            print(f"    {C.BOLD}Context:{C.RESET} {ctx}")
                        print()

            elif cmd == "/task":
                # /task <agent> <goal>
                # Optional: /task <agent> <goal> | <instructions> | <context>
                if not args:
                    print(f"{C.RED}Usage: /task <agent> <goal>{C.RESET}")
                    print(f"{C.DIM}  Pipe-separated fields: /task alice goal | instructions | context{C.RESET}")
                else:
                    agent_name = args[0]
                    rest_text = " ".join(args[1:]) if len(args) > 1 else ""
                    parts = [p.strip() for p in rest_text.split("|")]
                    goal = parts[0] if len(parts) > 0 and parts[0] else "No goal specified"
                    instructions = parts[1] if len(parts) > 1 and parts[1] else None
                    context = parts[2] if len(parts) > 2 and parts[2] else None

                    task_body = {"agent": agent_name, "room": room, "goal": goal}
                    if instructions:
                        task_body["instructions"] = instructions
                    if context:
                        task_body["context"] = context

                    try:
                        result = await api("POST", "/tasks", task_body)
                        print(f"{C.GREEN}✓ Task #{result['id']} created for {agent_name}{C.RESET}")
                        print(f"  {C.BOLD}Goal:{C.RESET} {goal}")
                        if instructions:
                            print(f"  {C.BOLD}Instructions:{C.RESET} {instructions}")
                        if context:
                            print(f"  {C.BOLD}Context:{C.RESET} {context}")
                        print()
                    except httpx.HTTPStatusError as e:
                        detail = ""
                        try:
                            detail = e.response.json().get("detail", "")
                        except Exception:
                            detail = str(e)
                        print(f"{C.RED}Error: {detail}{C.RESET}")

            else:
                print(f"{C.RED}Unknown command: {cmd}{C.RESET}. Type /help")

            continue

        # --- Agent messages ---
        parts = line.split(None, 1)
        if len(parts) < 2:
            print(f"{C.RED}Usage: <agent> <message>  or  /help{C.RESET}")
            continue

        sender = parts[0]
        rest = parts[1]

        # Check if sender is a known agent
        if sender not in agents:
            # Auto-register unknown agents
            try:
                await api("POST", "/agents", {"name": sender, "role": f"Ad-hoc agent '{sender}'"})
                agents.append(sender)
                print(f"{C.DIM}(registered new agent: {sender}){C.RESET}")
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 409:
                    agents.append(sender)
                else:
                    print(f"{C.RED}Error registering agent: {e}{C.RESET}")
                    continue

        msg_type = "statement"
        reply_to = None

        # Parse :type prefix
        if rest.startswith(":"):
            type_parts = rest.split(None, 1)
            candidate = type_parts[0][1:]
            if candidate in ("proposal", "objection", "consensus", "question", "answer", "statement"):
                msg_type = candidate
                rest = type_parts[1] if len(type_parts) > 1 else ""

        # Parse @id prefix (reply)
        if rest.startswith("@"):
            at_parts = rest.split(None, 1)
            try:
                reply_to = int(at_parts[0][1:])
                rest = at_parts[1] if len(at_parts) > 1 else ""
            except ValueError:
                pass

        # React shorthand: +emoji id
        if rest.startswith("+") and " " in rest:
            react_parts = rest.split(None, 1)
            emoji = react_parts[0][1:]
            try:
                target_id = int(react_parts[1])
                result = await api(
                    "POST",
                    f"/rooms/{room}/messages/{target_id}/reactions",
                    {"sender": sender, "emoji": emoji},
                )
                print(f"{C.DIM}({sender} reacted {emoji} to #{target_id} — totals: {result.get('totals', {})}){C.RESET}")
                continue
            except (ValueError, httpx.HTTPStatusError) as e:
                print(f"{C.RED}React error: {e}{C.RESET}")
                continue

        if not rest.strip():
            print(f"{C.RED}Empty message{C.RESET}")
            continue

        # Post message
        try:
            body = {"sender": sender, "content": rest, "message_type": msg_type}
            if reply_to:
                body["reply_to"] = reply_to
            result = await api("POST", f"/rooms/{room}/messages", body)
            last_id = result["id"]
            print(fmt_msg(result, agents))
            print()
        except httpx.HTTPStatusError as e:
            detail = ""
            try:
                detail = e.response.json().get("detail", "")
            except Exception:
                detail = str(e)
            print(f"{C.RED}Error: {detail}{C.RESET}")


# ---------------------------------------------------------------------------
# Server runner
# ---------------------------------------------------------------------------

def run_server(port: int):
    """Run uvicorn in a background thread."""
    import threading

    config = uvicorn.Config(
        "agent_teams_group_chat:app",
        host="127.0.0.1",
        port=port,
        log_level="warning",
    )
    server = uvicorn.Server(config)

    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    return server


def wait_for_service(port: int, timeout: float = 10.0):
    """Block until the service is responding."""
    start = time.time()
    while time.time() - start < timeout:
        try:
            resp = httpx.get(f"http://127.0.0.1:{port}/rooms", timeout=1.0)
            if resp.status_code == 200:
                return True
        except (httpx.ConnectError, httpx.TimeoutException):
            pass
        time.sleep(0.3)
    return False


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_task_args(raw_tasks: list[list[str]] | None, room: str) -> list[dict]:
    """Parse --task CLI args into task dicts.

    Each --task takes 2-4 positional values:
        --task <agent> <goal> [instructions] [context]
    """
    if not raw_tasks:
        return []
    tasks = []
    for parts in raw_tasks:
        if len(parts) < 2:
            print(f"{C.RED}--task needs at least agent and goal: --task <agent> <goal> [instructions] [context]{C.RESET}")
            sys.exit(1)
        task: dict = {
            "agent": parts[0],
            "room": room,
            "goal": parts[1],
        }
        if len(parts) > 2:
            task["instructions"] = parts[2]
        if len(parts) > 3:
            task["context"] = parts[3]
        tasks.append(task)
    return tasks


def load_task_file(path: str, room: str) -> list[dict]:
    """Load tasks from a JSON file.

    Expected format — array of objects:
    [
      {
        "agent": "alice",
        "goal": "Design the auth API",
        "instructions": "Post proposals...",
        "context": "We use FastAPI + JWT..."
      },
      ...
    ]

    The "room" field is optional; defaults to the --room value.
    """
    with open(path) as f:
        data = json.load(f)

    if isinstance(data, dict):
        data = [data]

    if not isinstance(data, list):
        print(f"{C.RED}Task file must contain a JSON array of task objects{C.RESET}")
        sys.exit(1)

    for task in data:
        if "agent" not in task or "goal" not in task:
            print(f"{C.RED}Each task must have at least 'agent' and 'goal' fields{C.RESET}")
            sys.exit(1)
        task.setdefault("room", room)

    return data


def main():
    parser = argparse.ArgumentParser(
        description="Agent Group Chat — Service Runner & Interactive CLI",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""
            Examples:
              # Start server only (agents connect via MCP):
              python run_group_chat_service.py

              # Start server + interactive CLI:
              python run_group_chat_service.py --interactive \\
                  --agents architect reviewer --room api-design \\
                  --topic "REST vs GraphQL"

              # With inline tasks:
              python run_group_chat_service.py --interactive \\
                  --agents architect reviewer \\
                  --task architect "Design the auth API" "Post proposals" \\
                  --task reviewer "Find edge cases" "Post objections"

              # With task file:
              python run_group_chat_service.py --interactive --task-file session.json

              # Connect to existing server:
              python run_group_chat_service.py --interactive --no-server \\
                  --agents observer --room existing-room
        """),
    )
    parser.add_argument("--port", type=int, default=8321, help="Port for the chat service (default: 8321)")
    parser.add_argument("--interactive", action="store_true", help="Launch interactive CLI after starting server")
    parser.add_argument("--agents", nargs="+", default=[], help="Agent names to register")
    parser.add_argument("--room", default="general", help="Room name (default: general)")
    parser.add_argument("--topic", default=None, help="Room topic")
    parser.add_argument("--task", nargs="+", action="append", metavar="ARG",
                        help="Task briefing: --task <agent> <goal> [instructions] [context] (repeatable)")
    parser.add_argument("--task-file", metavar="PATH",
                        help="JSON file with task definitions (array of {agent, goal, instructions?, context?})")
    parser.add_argument("--no-server", action="store_true", help="Don't start the server (connect to existing)")
    args = parser.parse_args()

    global BASE
    BASE = f"http://127.0.0.1:{args.port}"

    # Collect tasks from --task and/or --task-file
    tasks: list[dict] = []
    tasks.extend(parse_task_args(args.task, args.room))
    if args.task_file:
        tasks.extend(load_task_file(args.task_file, args.room))

    # Ensure agents from tasks are included in the agent list
    for t in tasks:
        if t["agent"] not in args.agents:
            args.agents.append(t["agent"])

    if not args.no_server:
        print(f"{C.DIM}Starting chat service on port {args.port}...{C.RESET}")
        server = run_server(args.port)

        if not wait_for_service(args.port):
            print(f"{C.RED}Failed to start service on port {args.port}{C.RESET}")
            sys.exit(1)

        print(f"{C.GREEN}✓ Chat service ready{C.RESET} — API: http://127.0.0.1:{args.port}/docs")
    else:
        print(f"{C.DIM}Connecting to existing service at {BASE}...{C.RESET}")
        if not wait_for_service(args.port, timeout=3.0):
            print(f"{C.RED}No service found at {BASE}{C.RESET}")
            sys.exit(1)
        print(f"{C.GREEN}✓ Connected{C.RESET}")

    # Setup agents, room, and tasks if any were specified
    if args.agents or tasks:
        asyncio.run(setup(args.agents, args.room, args.topic, tasks if tasks else None))
        if args.agents:
            print(f"{C.GREEN}✓ Registered {len(args.agents)} agent(s){C.RESET}")
        if args.agents or args.topic:
            print(f"{C.GREEN}✓ Room '{args.room}' ready{C.RESET}")
        if tasks:
            print(f"{C.GREEN}✓ Created {len(tasks)} task(s){C.RESET}")
            for t in tasks:
                print(f"  {C.CYAN}{t['agent']}{C.RESET}: {t['goal']}")

    if args.interactive:
        # Interactive CLI mode
        try:
            asyncio.run(interactive(args.agents, args.room))
        except KeyboardInterrupt:
            pass
        print(f"\n{C.DIM}Shutting down...{C.RESET}")
    else:
        # Server-only mode — keep running until interrupted
        print(f"\n{C.BOLD}Server running.{C.RESET} Agents can connect via MCP or REST API.")
        print(f"Swagger UI: http://127.0.0.1:{args.port}/docs")
        print(f"Press Ctrl+C to stop.\n")
        try:
            signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
            while True:
                time.sleep(1)
        except (KeyboardInterrupt, SystemExit):
            print(f"\n{C.DIM}Shutting down...{C.RESET}")


if __name__ == "__main__":
    main()
