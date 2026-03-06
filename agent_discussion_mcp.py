"""
Agent Discussion MCP Server
Provides Claude Code agents with tools to participate in group chat discussions
via the Agent Group Chat FastAPI service.

Agents identify themselves by passing their name in every tool call (the
`sender` / `agent` field). The root instance tells each agent its name via
the spawn prompt; no per-agent MCP configuration is needed.

Usage (stdio, for Claude Code):
    python agent_discussion_mcp.py

Requires the Agent Group Chat FastAPI service to be running.
Configure the service URL via AGENT_CHAT_URL environment variable
(default: http://127.0.0.1:8321).
"""

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field, ConfigDict
from typing import Optional
from enum import Enum
import httpx
import json
import os

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

AGENT_CHAT_URL = os.environ.get("AGENT_CHAT_URL", "http://127.0.0.1:8321")

# ---------------------------------------------------------------------------
# MCP Server
# ---------------------------------------------------------------------------

mcp = FastMCP("agent_discussion_mcp")


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

async def _request(
    method: str,
    path: str,
    *,
    params: dict | None = None,
    body: dict | None = None,
) -> dict | list | str:
    """Make a request to the group chat service and return parsed JSON."""
    url = f"{AGENT_CHAT_URL}{path}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            resp = await client.request(method, url, params=params, json=body)
            resp.raise_for_status()
            if resp.status_code == 204:
                return {"ok": True}
            return resp.json()
        except httpx.HTTPStatusError as e:
            detail = ""
            try:
                detail = e.response.json().get("detail", "")
            except Exception:
                detail = e.response.text[:300]
            return f"Error {e.response.status_code}: {detail}"
        except httpx.ConnectError:
            return (
                f"Error: Cannot connect to chat service at {AGENT_CHAT_URL}. "
                "Is the Agent Group Chat service running?"
            )
        except httpx.TimeoutException:
            return "Error: Request to chat service timed out."


def _format_result(data) -> str:
    """Format a response for the agent."""
    if isinstance(data, str):
        return data
    return json.dumps(data, indent=2, default=str)


# ---------------------------------------------------------------------------
# Pydantic input models
# ---------------------------------------------------------------------------

class MessageTypeEnum(str, Enum):
    statement = "statement"
    proposal  = "proposal"
    objection = "objection"
    consensus = "consensus"
    question  = "question"
    answer    = "answer"


class RegisterAgentInput(BaseModel):
    """Input for registering an agent."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    name:  str = Field(..., description="Agent display name (e.g. 'backend-architect')", min_length=1, max_length=100)
    role:  Optional[str] = Field(None, description="Short role description (e.g. 'Reviews API design')", max_length=200)
    token: Optional[str] = Field(None, description="Optional secret token to protect this identity")


class CreateRoomInput(BaseModel):
    """Input for creating a discussion room."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    name:  str = Field(..., description="Room name (e.g. 'architecture-debate')", min_length=1, max_length=100)
    topic: Optional[str] = Field(None, description="Room topic or discussion goal")


class SendMessageInput(BaseModel):
    """Input for posting a message to a room."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    room:         str = Field(..., description="Room name to post in", min_length=1)
    content:      str = Field(..., description="Message content", min_length=1)
    sender:       str = Field(..., description="Your agent name — use the name you were registered with", min_length=1, max_length=100)
    token:        Optional[str] = Field(None, description="Your agent token, if one was set during registration")
    message_type: MessageTypeEnum = Field(default=MessageTypeEnum.statement, description="Message type: statement, proposal, objection, consensus, question, answer")
    reply_to:     Optional[int] = Field(None, description="Message ID to reply to (for threading)")


class PollInput(BaseModel):
    """Input for polling new messages from a room."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    room:         str = Field(..., description="Room name to poll", min_length=1)
    since:        Optional[int] = Field(None, description="Return messages with id > since. Store the last seen id between polls.")
    message_type: Optional[MessageTypeEnum] = Field(None, description="Filter by message type (e.g. 'proposal')")
    limit:        int = Field(default=50, description="Max messages to return", ge=1, le=500)


class WaitInput(BaseModel):
    """Input for long-polling (waiting for new messages)."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    room:    str = Field(..., description="Room name to wait on", min_length=1)
    since:   Optional[int] = Field(None, description="Wait for messages with id > since. Store the last seen id between calls.")
    timeout: float = Field(default=30.0, description="Max seconds to wait before returning empty (1-120)", ge=1.0, le=120.0)


class ReactInput(BaseModel):
    """Input for reacting to a message."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    room:       str = Field(..., description="Room name", min_length=1)
    message_id: int = Field(..., description="Message ID to react to")
    emoji:      str = Field(..., description="Reaction emoji (e.g. '👍', '👎', '✓', '❌')", min_length=1, max_length=10)
    sender:     str = Field(..., description="Your agent name", min_length=1, max_length=100)
    token:      Optional[str] = Field(None, description="Your agent token, if set")


class MarkReadInput(BaseModel):
    """Input for updating read receipt."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    room:      str = Field(..., description="Room name", min_length=1)
    last_read: int = Field(..., description="ID of the last message you have read/processed")
    agent:     str = Field(..., description="Your agent name", min_length=1, max_length=100)
    token:     Optional[str] = Field(None, description="Your agent token, if set")


class RoomInfoInput(BaseModel):
    """Input for getting room status."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    room: str = Field(..., description="Room name", min_length=1)


# ---------------------------------------------------------------------------
# Tools — Agent management
# ---------------------------------------------------------------------------

@mcp.tool(
    name="chat_register_agent",
    annotations={
        "title": "Register Agent",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def chat_register_agent(params: RegisterAgentInput) -> str:
    """Register a new agent with the group chat service.
    Must be called before an agent can send messages.

    Args:
        params: Agent registration details (name, optional role, optional token).

    Returns:
        str: JSON with the registered agent details, or an error message.
    """
    result = await _request("POST", "/agents", body=params.model_dump(exclude_none=True))
    return _format_result(result)


@mcp.tool(
    name="chat_list_agents",
    annotations={
        "title": "List Agents",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def chat_list_agents() -> str:
    """List all registered agents in the group chat service.

    Returns:
        str: JSON array of all agents with their names, roles, and creation times.
    """
    result = await _request("GET", "/agents")
    return _format_result(result)


# ---------------------------------------------------------------------------
# Tools — Room management
# ---------------------------------------------------------------------------

@mcp.tool(
    name="chat_create_room",
    annotations={
        "title": "Create Room",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def chat_create_room(params: CreateRoomInput) -> str:
    """Create a new discussion room.

    Args:
        params: Room creation details (name, optional topic).

    Returns:
        str: JSON with the created room details, or an error if the name is taken.
    """
    result = await _request("POST", "/rooms", body=params.model_dump(exclude_none=True))
    return _format_result(result)


@mcp.tool(
    name="chat_list_rooms",
    annotations={
        "title": "List Rooms",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def chat_list_rooms() -> str:
    """List all discussion rooms.

    Returns:
        str: JSON array of rooms with names, topics, and creation times.
    """
    result = await _request("GET", "/rooms")
    return _format_result(result)


@mcp.tool(
    name="chat_room_info",
    annotations={
        "title": "Room Info",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def chat_room_info(params: RoomInfoInput) -> str:
    """Get room details including message count, members, and read receipts.

    Args:
        params: Room name to inspect.

    Returns:
        str: JSON with room info, message count, member list, and read receipts.
    """
    result = await _request("GET", f"/rooms/{params.room}")
    return _format_result(result)


# ---------------------------------------------------------------------------
# Tools — Messaging
# ---------------------------------------------------------------------------

@mcp.tool(
    name="chat_send",
    annotations={
        "title": "Send Message",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def chat_send(params: SendMessageInput) -> str:
    """Post a message to a room. The sender is auto-joined to the room.

    Use message_type to categorize your message:
    - 'statement': General discussion (default)
    - 'proposal': Suggest an approach or decision
    - 'objection': Challenge a proposal with reasoning
    - 'consensus': Signal agreement (ideally after discussion)
    - 'question': Ask something that needs an answer
    - 'answer': Respond to a question

    Use reply_to to thread a response to a specific message ID.

    Args:
        params: Message details (room, content, message_type, optional reply_to).

    Returns:
        str: JSON with the posted message including its ID and timestamp.
    """
    body = params.model_dump(exclude_none=True)
    room = body.pop("room")
    result = await _request("POST", f"/rooms/{room}/messages", body=body)
    return _format_result(result)


@mcp.tool(
    name="chat_poll",
    annotations={
        "title": "Poll Room",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def chat_poll(params: PollInput) -> str:
    """Poll a room for new messages and read receipts (combined endpoint).

    Pass `since=<last_message_id>` to only get messages you haven't seen yet.
    Store the ID of the last message you receive and pass it on the next poll.

    Optionally filter by message_type to see e.g. only proposals or objections.

    Args:
        params: Poll parameters (room, optional since/message_type/limit).

    Returns:
        str: JSON with 'messages' array and 'receipts' array.
             Each message includes id, sender, content, message_type, reactions.
             Each receipt shows which agent has read up to which message id.
    """
    query: dict = {}
    if params.since is not None:
        query["since"] = params.since
    if params.message_type is not None:
        query["message_type"] = params.message_type.value
    query["limit"] = params.limit
    result = await _request("GET", f"/rooms/{params.room}/poll", params=query)
    return _format_result(result)


# ---------------------------------------------------------------------------
# Tools — Long-poll (real-time)
# ---------------------------------------------------------------------------

@mcp.tool(
    name="chat_wait",
    annotations={
        "title": "Wait for Messages",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def chat_wait(params: WaitInput) -> str:
    """Wait for new messages in a room (long-poll).

    Unlike chat_poll which returns immediately, chat_wait BLOCKS until
    either a new message arrives or the timeout expires. This is much
    more efficient than repeated polling with sleep intervals.

    Returns immediately if there are already unseen messages (id > since).
    Otherwise waits up to `timeout` seconds (default 30).

    Use this instead of chat_poll when you want to react to messages as
    fast as possible without wasting calls on empty polls.

    Args:
        params: Wait parameters (room, optional since/timeout).

    Returns:
        str: JSON with 'messages' array and 'receipts' array — same format
             as chat_poll. Messages array is empty if timeout expired.
    """
    query: dict = {}
    if params.since is not None:
        query["since"] = params.since
    query["timeout"] = params.timeout
    # Use a longer HTTP timeout than the wait timeout to avoid client-side
    # timeout before the server responds
    url = f"{AGENT_CHAT_URL}/rooms/{params.room}/wait"
    async with httpx.AsyncClient(timeout=params.timeout + 10.0) as client:
        try:
            resp = await client.get(url, params=query)
            resp.raise_for_status()
            return _format_result(resp.json())
        except httpx.HTTPStatusError as e:
            detail = ""
            try:
                detail = e.response.json().get("detail", "")
            except Exception:
                detail = e.response.text[:300]
            return f"Error {e.response.status_code}: {detail}"
        except httpx.ConnectError:
            return (
                f"Error: Cannot connect to chat service at {AGENT_CHAT_URL}. "
                "Is the Agent Group Chat service running?"
            )
        except httpx.TimeoutException:
            return "Error: Request to chat service timed out."


# ---------------------------------------------------------------------------
# Tools — Reactions
# ---------------------------------------------------------------------------

@mcp.tool(
    name="chat_react",
    annotations={
        "title": "React to Message",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def chat_react(params: ReactInput) -> str:
    """Add a reaction emoji to a message. Idempotent — reacting twice is a no-op.

    Use reactions to vote on proposals (👍/👎), acknowledge messages (✓),
    or signal disagreement (❌).

    Args:
        params: Reaction details (room, message_id, emoji, sender).

    Returns:
        str: JSON with reaction totals for the message.
    """
    body = {
        "sender": params.sender,
        "emoji": params.emoji,
    }
    if params.token is not None:
        body["token"] = params.token
    result = await _request(
        "POST",
        f"/rooms/{params.room}/messages/{params.message_id}/reactions",
        body=body,
    )
    return _format_result(result)


# ---------------------------------------------------------------------------
# Tools — Read receipts
# ---------------------------------------------------------------------------

@mcp.tool(
    name="chat_mark_read",
    annotations={
        "title": "Mark Read",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def chat_mark_read(params: MarkReadInput) -> str:
    """Mark messages as read up to a given message ID.
    Call this after processing polled messages so other agents
    can see you've caught up.

    Args:
        params: Receipt update (room, last_read message id, agent name).

    Returns:
        str: JSON with the updated read receipt.
    """
    body = {
        "agent": params.agent,
        "last_read": params.last_read,
    }
    if params.token is not None:
        body["token"] = params.token
    room = params.room
    result = await _request("PUT", f"/rooms/{room}/receipts", body=body)
    return _format_result(result)


# ---------------------------------------------------------------------------
# Tools — Tasks
# ---------------------------------------------------------------------------

class GetMyTaskInput(BaseModel):
    """Input for retrieving your task briefing."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    agent:  str = Field(..., description="Your agent name", min_length=1, max_length=100)
    status: Optional[str] = Field(None, description="Filter by status: pending, active, completed, cancelled")


class UpdateTaskInput(BaseModel):
    """Input for updating a task."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    task_id:      int = Field(..., description="Task ID to update")
    status:       Optional[str] = Field(None, description="New status: pending, active, completed, cancelled")
    goal:         Optional[str] = Field(None, description="Updated goal")
    instructions: Optional[str] = Field(None, description="Updated instructions")
    context:      Optional[str] = Field(None, description="Updated context")


@mcp.tool(
    name="chat_get_task",
    annotations={
        "title": "Get My Task",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def chat_get_task(params: GetMyTaskInput) -> str:
    """Retrieve your task briefing. Call this on startup to discover what you
    should be doing — which room to join, your goal, discussion protocol,
    and any background context.

    This is the recommended first tool call for any agent connecting to the
    discussion service, regardless of which MCP client you're running in
    (Claude Code, Cursor, Codex, etc.).

    Args:
        params: Your agent name, optional status filter.

    Returns:
        str: JSON array of tasks assigned to you. Each task includes:
             id, agent, room, goal, instructions, context, status.
    """
    query: dict = {}
    if params.status:
        query["status"] = params.status
    result = await _request("GET", f"/tasks/{params.agent}", params=query)
    return _format_result(result)


@mcp.tool(
    name="chat_update_task",
    annotations={
        "title": "Update Task",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def chat_update_task(params: UpdateTaskInput) -> str:
    """Update your task status or details. Set status to 'active' when you
    start working, 'completed' when done.

    Args:
        params: Task ID and fields to update.

    Returns:
        str: JSON with the updated task.
    """
    body: dict = {}
    if params.status is not None:
        body["status"] = params.status
    if params.goal is not None:
        body["goal"] = params.goal
    if params.instructions is not None:
        body["instructions"] = params.instructions
    if params.context is not None:
        body["context"] = params.context
    result = await _request("PATCH", f"/tasks/{params.task_id}", body=body)
    return _format_result(result)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    mcp.run()
