"""
Agent Group Chat Service
A lightweight FastAPI + SQLite service for multi-agent group discussions.

Any MCP-compatible client (Claude Code, Cursor, Codex, or custom agents)
can participate via the companion MCP server (agent_discussion_mcp.py),
or by calling the REST API directly.

Features:
  - Rooms with topics
  - Typed messages (statement, proposal, objection, consensus, question, answer)
  - Threading via reply_to
  - Reactions (idempotent)
  - Read receipts
  - Combined poll endpoint (messages + receipts in one call)
  - Task briefings for agent bootstrapping
  - Agent registration with optional token-hash auth
"""

from fastapi import FastAPI, HTTPException, Depends, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from contextlib import asynccontextmanager
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, relationship, selectinload
from sqlalchemy import (
    Column, Integer, String, Text, DateTime, ForeignKey, Enum as SAEnum,
    Boolean, UniqueConstraint, select, func, and_,
)
from pydantic import BaseModel, Field
from datetime import datetime, timezone
from typing import Optional
from enum import Enum
import asyncio
import hashlib
import json as _json


# ---------------------------------------------------------------------------
# Database setup
# ---------------------------------------------------------------------------

DATABASE_URL = "sqlite+aiosqlite:///./agent_chat.db"

engine = create_async_engine(DATABASE_URL, echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------------------------
# Real-time pub/sub broadcaster
# ---------------------------------------------------------------------------

class RoomBroadcaster:
    """In-memory pub/sub for pushing events to SSE and long-poll listeners.

    Each subscriber gets an asyncio.Queue. When an event is published to a
    room, it is pushed to every subscriber queue for that room.
    """

    def __init__(self):
        # room_name -> list[asyncio.Queue]
        self._subscribers: dict[str, list[asyncio.Queue]] = {}

    def subscribe(self, room_name: str) -> asyncio.Queue:
        """Create a new subscriber queue for a room."""
        queue: asyncio.Queue = asyncio.Queue()
        self._subscribers.setdefault(room_name, []).append(queue)
        return queue

    def unsubscribe(self, room_name: str, queue: asyncio.Queue) -> None:
        """Remove a subscriber queue."""
        subs = self._subscribers.get(room_name, [])
        try:
            subs.remove(queue)
        except ValueError:
            pass
        if not subs:
            self._subscribers.pop(room_name, None)

    def publish(self, room_name: str, event_type: str, data: dict) -> None:
        """Push an event to all subscribers of a room.

        event_type: 'message', 'reaction', 'receipt', etc.
        data: JSON-serializable dict.
        """
        payload = {"event": event_type, "data": data}
        for queue in self._subscribers.get(room_name, []):
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                pass  # Slow consumer — drop the event

    @property
    def subscriber_count(self) -> dict[str, int]:
        """Return {room_name: count} for diagnostics."""
        return {k: len(v) for k, v in self._subscribers.items()}


broadcaster = RoomBroadcaster()


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class MessageType(str, Enum):
    statement = "statement"
    proposal  = "proposal"
    objection = "objection"
    consensus = "consensus"
    question  = "question"
    answer    = "answer"


class TaskStatus(str, Enum):
    pending    = "pending"
    active     = "active"
    completed  = "completed"
    cancelled  = "cancelled"


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class Agent(Base):
    __tablename__ = "agents"

    id         = Column(Integer, primary_key=True, index=True)
    name       = Column(String(100), unique=True, nullable=False, index=True)
    role       = Column(String(200), nullable=True)
    token_hash = Column(String(64), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    memberships = relationship("RoomMember", back_populates="agent", cascade="all, delete-orphan")


class Room(Base):
    __tablename__ = "rooms"

    id         = Column(Integer, primary_key=True, index=True)
    name       = Column(String(100), unique=True, nullable=False, index=True)
    topic      = Column(Text, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    messages   = relationship("Message", back_populates="room", cascade="all, delete-orphan")
    receipts   = relationship("ReadReceipt", back_populates="room", cascade="all, delete-orphan")
    members    = relationship("RoomMember", back_populates="room", cascade="all, delete-orphan")


class RoomMember(Base):
    """Tracks which agents have joined which rooms."""
    __tablename__ = "room_members"

    id        = Column(Integer, primary_key=True, index=True)
    room_id   = Column(Integer, ForeignKey("rooms.id"), nullable=False, index=True)
    agent_id  = Column(Integer, ForeignKey("agents.id"), nullable=False, index=True)
    joined_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    __table_args__ = (
        UniqueConstraint("room_id", "agent_id", name="uq_room_member"),
    )

    room  = relationship("Room", back_populates="members")
    agent = relationship("Agent", back_populates="memberships")


class Message(Base):
    __tablename__ = "messages"

    id           = Column(Integer, primary_key=True, index=True)
    room_id      = Column(Integer, ForeignKey("rooms.id"), nullable=False, index=True)
    sender       = Column(String(100), nullable=False)
    content      = Column(Text, nullable=False)
    message_type = Column(
        SAEnum(MessageType, values_callable=lambda e: [x.value for x in e]),
        nullable=False,
        default=MessageType.statement,
        server_default="statement",
    )
    reply_to     = Column(Integer, ForeignKey("messages.id"), nullable=True)
    created_at   = Column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)

    room      = relationship("Room", back_populates="messages")
    reactions = relationship("Reaction", back_populates="message", cascade="all, delete-orphan")


class Reaction(Base):
    __tablename__ = "reactions"

    id         = Column(Integer, primary_key=True, index=True)
    message_id = Column(Integer, ForeignKey("messages.id"), nullable=False, index=True)
    sender     = Column(String(100), nullable=False)
    emoji      = Column(String(10), nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    __table_args__ = (
        UniqueConstraint("message_id", "sender", "emoji", name="uq_reaction"),
    )

    message = relationship("Message", back_populates="reactions")


class ReadReceipt(Base):
    __tablename__ = "read_receipts"

    id         = Column(Integer, primary_key=True, index=True)
    room_id    = Column(Integer, ForeignKey("rooms.id"), nullable=False, index=True)
    agent      = Column(String(100), nullable=False)
    last_read  = Column(Integer, nullable=False)
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc),
                        onupdate=lambda: datetime.now(timezone.utc))

    __table_args__ = (
        UniqueConstraint("room_id", "agent", name="uq_receipt"),
    )

    room = relationship("Room", back_populates="receipts")


class Task(Base):
    """A task briefing that agents can retrieve on startup.

    Tasks are the entry point for client-agnostic workflows: any MCP client
    (Claude Code, Cursor, Codex, ...) can connect, call GET /tasks or the
    MCP tool chat_get_task, and discover what it should be doing — which room
    to join, what role to play, and what the discussion protocol is.
    """
    __tablename__ = "tasks"

    id           = Column(Integer, primary_key=True, index=True)
    agent        = Column(String(100), ForeignKey("agents.name"), nullable=False, index=True)
    room         = Column(String(100), nullable=False)
    goal         = Column(Text, nullable=False)
    instructions = Column(Text, nullable=True)
    context      = Column(Text, nullable=True)
    status       = Column(
        SAEnum(TaskStatus, values_callable=lambda e: [x.value for x in e]),
        nullable=False,
        default=TaskStatus.pending,
        server_default="pending",
    )
    created_at   = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at   = Column(DateTime, default=lambda: datetime.now(timezone.utc),
                          onupdate=lambda: datetime.now(timezone.utc))


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    await engine.dispose()


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Agent Group Chat",
    description=(
        "Multi-agent group discussion service with rooms, typed messages, "
        "reactions, read receipts, tasks, and a combined poll endpoint. "
        "Designed for use with any MCP-compatible AI coding agent — "
        "Claude Code, Cursor, Codex, or custom agents."
    ),
    version="2.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


async def get_db():
    async with SessionLocal() as session:
        yield session


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------

# --- Agents ---

class AgentCreate(BaseModel):
    name:  str = Field(..., min_length=1, max_length=100)
    role:  Optional[str] = Field(None, max_length=200)
    token: Optional[str] = None

class AgentOut(BaseModel):
    id:         int
    name:       str
    role:       Optional[str]
    created_at: datetime
    model_config = {"from_attributes": True}


# --- Rooms ---

class RoomCreate(BaseModel):
    name:  str = Field(..., min_length=1, max_length=100)
    topic: Optional[str] = None

class RoomOut(BaseModel):
    id:         int
    name:       str
    topic:      Optional[str]
    created_at: datetime
    model_config = {"from_attributes": True}


# --- Messages ---

class MessageCreate(BaseModel):
    sender:       str         = Field(..., min_length=1, max_length=100)
    token:        Optional[str] = None
    content:      str         = Field(..., min_length=1)
    message_type: MessageType = MessageType.statement
    reply_to:     Optional[int] = None

class ReactionSummary(BaseModel):
    emoji:   str
    count:   int
    senders: list[str]

class MessageOut(BaseModel):
    id:           int
    room_id:      int
    sender:       str
    content:      str
    message_type: MessageType
    reply_to:     Optional[int]
    created_at:   datetime
    reactions:    list[ReactionSummary] = []
    model_config = {"from_attributes": True}


# --- Reactions ---

class ReactionCreate(BaseModel):
    sender: str = Field(..., min_length=1, max_length=100)
    token:  Optional[str] = None
    emoji:  str = Field(..., min_length=1, max_length=10)

class ReactionOut(BaseModel):
    message_id: int
    emoji:      str
    totals:     dict[str, int]


# --- Receipts ---

class ReceiptUpdate(BaseModel):
    agent:     str = Field(..., min_length=1, max_length=100)
    token:     Optional[str] = None
    last_read: int

class ReceiptOut(BaseModel):
    agent:      str
    last_read:  int
    updated_at: datetime
    model_config = {"from_attributes": True}


# --- Combined ---

class RoomStatus(BaseModel):
    room:          RoomOut
    message_count: int
    members:       list[AgentOut]
    receipts:      list[ReceiptOut]

class PollResponse(BaseModel):
    messages: list[MessageOut]
    receipts: list[ReceiptOut]


# --- Tasks ---

class TaskCreate(BaseModel):
    agent:        str = Field(..., min_length=1, max_length=100,
                              description="Agent name this task is assigned to")
    room:         str = Field(..., min_length=1, max_length=100,
                              description="Room the agent should join")
    goal:         str = Field(..., min_length=1,
                              description="What the agent should accomplish")
    instructions: Optional[str] = Field(None,
                              description="Discussion protocol, message type rules, completion conditions")
    context:      Optional[str] = Field(None,
                              description="Background info: code snippets, specs, file paths, etc.")

class TaskUpdate(BaseModel):
    status:       Optional[TaskStatus] = None
    goal:         Optional[str] = None
    instructions: Optional[str] = None
    context:      Optional[str] = None

class TaskOut(BaseModel):
    id:           int
    agent:        str
    room:         str
    goal:         str
    instructions: Optional[str]
    context:      Optional[str]
    status:       TaskStatus
    created_at:   datetime
    updated_at:   datetime
    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def require_agent(name: str, token: Optional[str], db: AsyncSession) -> Agent:
    """
    Look up a registered agent by name and verify their token.
    Raises 404 if not registered, 403 on token mismatch.
    """
    result = await db.execute(select(Agent).where(Agent.name == name))
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(404, f"Agent '{name}' is not registered. POST /agents first.")

    if agent.token_hash is None and token is None:
        return agent
    if agent.token_hash is None and token is not None:
        raise HTTPException(403, f"Agent '{name}' was registered without a token")
    if agent.token_hash is not None and token is None:
        raise HTTPException(403, f"Agent '{name}' requires a token")
    if hash_token(token) != agent.token_hash:
        raise HTTPException(403, "Invalid token for this agent")

    return agent


async def require_room(room_name: str, db: AsyncSession) -> Room:
    """Look up a room by name or raise 404."""
    result = await db.execute(select(Room).where(Room.name == room_name))
    room = result.scalar_one_or_none()
    if not room:
        raise HTTPException(404, f"Room '{room_name}' not found")
    return room


def build_message_out(msg: Message) -> MessageOut:
    """Convert a Message ORM object to its Pydantic output schema."""
    reaction_map: dict[str, list[str]] = {}
    for r in msg.reactions:
        reaction_map.setdefault(r.emoji, []).append(r.sender)
    reactions = [
        ReactionSummary(emoji=e, count=len(s), senders=s)
        for e, s in reaction_map.items()
    ]
    return MessageOut(
        id=msg.id,
        room_id=msg.room_id,
        sender=msg.sender,
        content=msg.content,
        message_type=msg.message_type,
        reply_to=msg.reply_to,
        created_at=msg.created_at,
        reactions=reactions,
    )


# ---------------------------------------------------------------------------
# Agents
# ---------------------------------------------------------------------------

@app.post("/agents", response_model=AgentOut, status_code=201, tags=["Agents"])
async def register_agent(body: AgentCreate, db: AsyncSession = Depends(get_db)):
    """
    Register an agent. Must be called before posting messages.
    Optionally include a token to protect the identity — all future
    requests from this sender must include the same token.
    """
    existing = await db.execute(select(Agent).where(Agent.name == body.name))
    if existing.scalar_one_or_none():
        raise HTTPException(409, f"Agent '{body.name}' already exists")

    agent = Agent(
        name=body.name,
        role=body.role,
        token_hash=hash_token(body.token) if body.token else None,
    )
    db.add(agent)
    await db.commit()
    await db.refresh(agent)
    return agent


@app.get("/agents", response_model=list[AgentOut], tags=["Agents"])
async def list_agents(db: AsyncSession = Depends(get_db)):
    """List all registered agents."""
    result = await db.execute(select(Agent).order_by(Agent.created_at))
    return result.scalars().all()


@app.get("/agents/{agent_name}", response_model=AgentOut, tags=["Agents"])
async def get_agent(agent_name: str, db: AsyncSession = Depends(get_db)):
    """Get a single agent by name."""
    result = await db.execute(select(Agent).where(Agent.name == agent_name))
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(404, f"Agent '{agent_name}' not found")
    return agent


# ---------------------------------------------------------------------------
# Rooms
# ---------------------------------------------------------------------------

@app.post("/rooms", response_model=RoomOut, status_code=201, tags=["Rooms"])
async def create_room(body: RoomCreate, db: AsyncSession = Depends(get_db)):
    """Create a new discussion room."""
    existing = await db.execute(select(Room).where(Room.name == body.name))
    if existing.scalar_one_or_none():
        raise HTTPException(409, f"Room '{body.name}' already exists")
    room = Room(name=body.name, topic=body.topic)
    db.add(room)
    await db.commit()
    await db.refresh(room)
    return room


@app.get("/rooms", response_model=list[RoomOut], tags=["Rooms"])
async def list_rooms(db: AsyncSession = Depends(get_db)):
    """List all rooms."""
    result = await db.execute(select(Room).order_by(Room.created_at))
    return result.scalars().all()


@app.get("/rooms/{room_name}", response_model=RoomStatus, tags=["Rooms"])
async def get_room(room_name: str, db: AsyncSession = Depends(get_db)):
    """Get room details, message count, members, and read receipts."""
    room = await require_room(room_name, db)

    count_result = await db.execute(
        select(func.count()).where(Message.room_id == room.id)
    )
    count = count_result.scalar()

    members_result = await db.execute(
        select(Agent)
        .join(RoomMember, RoomMember.agent_id == Agent.id)
        .where(RoomMember.room_id == room.id)
        .order_by(RoomMember.joined_at)
    )
    members = members_result.scalars().all()

    receipts_result = await db.execute(
        select(ReadReceipt).where(ReadReceipt.room_id == room.id)
    )
    receipts = receipts_result.scalars().all()

    return RoomStatus(
        room=RoomOut.model_validate(room),
        message_count=count,
        members=[AgentOut.model_validate(a) for a in members],
        receipts=[ReceiptOut.model_validate(r) for r in receipts],
    )


@app.delete("/rooms/{room_name}", status_code=204, tags=["Rooms"])
async def delete_room(room_name: str, db: AsyncSession = Depends(get_db)):
    """Delete a room and all its messages."""
    room = await require_room(room_name, db)
    await db.delete(room)
    await db.commit()


# ---------------------------------------------------------------------------
# Room membership
# ---------------------------------------------------------------------------

@app.post("/rooms/{room_name}/join", response_model=AgentOut, status_code=200, tags=["Rooms"])
async def join_room(
    room_name: str,
    sender: str   = Query(..., min_length=1, max_length=100),
    token: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """Join a room. Agents are automatically joined when they post, but this
    allows explicit join for lurking / read-only participation."""
    room = await require_room(room_name, db)
    agent = await require_agent(sender, token, db)
    await _ensure_membership(room, agent, db)
    return agent


async def _ensure_membership(room: Room, agent: Agent, db: AsyncSession) -> None:
    """Add agent to room if not already a member."""
    existing = await db.execute(
        select(RoomMember).where(and_(
            RoomMember.room_id  == room.id,
            RoomMember.agent_id == agent.id,
        ))
    )
    if not existing.scalar_one_or_none():
        db.add(RoomMember(room_id=room.id, agent_id=agent.id))


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------

@app.post("/rooms/{room_name}/messages", response_model=MessageOut, status_code=201, tags=["Messages"])
async def post_message(
    room_name: str,
    body: MessageCreate,
    db: AsyncSession = Depends(get_db),
):
    """Post a message to a room. Auto-joins the sender if not already a member."""
    room = await require_room(room_name, db)
    agent = await require_agent(body.sender, body.token, db)

    # Auto-join on first post
    await _ensure_membership(room, agent, db)

    if body.reply_to:
        parent = await db.get(Message, body.reply_to)
        if not parent or parent.room_id != room.id:
            raise HTTPException(404, "reply_to message not found in this room")

    msg = Message(
        room_id=room.id,
        sender=agent.name,
        content=body.content,
        message_type=body.message_type,
        reply_to=body.reply_to,
    )
    db.add(msg)
    await db.commit()
    await db.refresh(msg, ["reactions"])

    out = build_message_out(msg)

    # Broadcast to SSE / long-poll subscribers
    broadcaster.publish(room_name, "message", out.model_dump(mode="json"))

    return out


@app.get("/rooms/{room_name}/messages", response_model=list[MessageOut], tags=["Messages"])
async def get_messages(
    room_name: str,
    since: Optional[int]             = Query(None, description="Return messages with id > since"),
    message_type: Optional[MessageType] = Query(None, description="Filter by message type"),
    limit: int                       = Query(100, ge=1, le=500),
    db: AsyncSession                 = Depends(get_db),
):
    """
    Poll for messages. Pass `since=<last_seen_id>` to get only new ones.
    Optionally filter by `message_type` (e.g. ?message_type=proposal to
    see only proposals, or ?message_type=objection for unresolved objections).
    """
    room = await require_room(room_name, db)

    q = (
        select(Message)
        .where(Message.room_id == room.id)
        .options(selectinload(Message.reactions))
    )
    if since is not None:
        q = q.where(Message.id > since)
    if message_type is not None:
        q = q.where(Message.message_type == message_type)
    q = q.order_by(Message.id).limit(limit)

    msgs_result = await db.execute(q)
    msgs = msgs_result.scalars().all()

    return [build_message_out(msg) for msg in msgs]


# ---------------------------------------------------------------------------
# Poll (combined messages + receipts)
# ---------------------------------------------------------------------------

@app.get("/rooms/{room_name}/poll", response_model=PollResponse, tags=["Messages"])
async def poll_room(
    room_name: str,
    since: Optional[int]             = Query(None, description="Return messages with id > since"),
    message_type: Optional[MessageType] = Query(None, description="Filter by message type"),
    limit: int                       = Query(100, ge=1, le=500),
    db: AsyncSession                 = Depends(get_db),
):
    """
    Combined poll: returns new messages AND current read receipts in one call.
    This is the recommended endpoint for agent polling loops — it halves
    the number of round-trips compared to calling /messages + /receipts.
    """
    room = await require_room(room_name, db)

    # Messages
    q = (
        select(Message)
        .where(Message.room_id == room.id)
        .options(selectinload(Message.reactions))
    )
    if since is not None:
        q = q.where(Message.id > since)
    if message_type is not None:
        q = q.where(Message.message_type == message_type)
    q = q.order_by(Message.id).limit(limit)

    msgs_result = await db.execute(q)
    msgs = msgs_result.scalars().all()

    # Receipts
    receipts_result = await db.execute(
        select(ReadReceipt).where(ReadReceipt.room_id == room.id)
    )
    receipts = receipts_result.scalars().all()

    return PollResponse(
        messages=[build_message_out(msg) for msg in msgs],
        receipts=[ReceiptOut.model_validate(r) for r in receipts],
    )


# ---------------------------------------------------------------------------
# Reactions
# ---------------------------------------------------------------------------

@app.post("/rooms/{room_name}/messages/{message_id}/reactions",
          response_model=ReactionOut, status_code=201, tags=["Reactions"])
async def add_reaction(
    room_name:  str,
    message_id: int,
    body:       ReactionCreate,
    db:         AsyncSession = Depends(get_db),
):
    """Add a reaction (emoji) to a message. Idempotent — same sender+emoji is a no-op."""
    room = await require_room(room_name, db)
    await require_agent(body.sender, body.token, db)

    msg = await db.get(Message, message_id)
    if not msg or msg.room_id != room.id:
        raise HTTPException(404, "Message not found in this room")

    existing = await db.execute(
        select(Reaction).where(and_(
            Reaction.message_id == message_id,
            Reaction.sender     == body.sender,
            Reaction.emoji      == body.emoji,
        ))
    )
    if not existing.scalar_one_or_none():
        reaction = Reaction(message_id=message_id, sender=body.sender, emoji=body.emoji)
        db.add(reaction)
        await db.commit()

    await db.refresh(msg, ["reactions"])
    totals: dict[str, int] = {}
    for r in msg.reactions:
        totals[r.emoji] = totals.get(r.emoji, 0) + 1

    out = ReactionOut(message_id=message_id, emoji=body.emoji, totals=totals)

    # Broadcast reaction event
    broadcaster.publish(room_name, "reaction", out.model_dump(mode="json"))

    return out


@app.delete("/rooms/{room_name}/messages/{message_id}/reactions",
            status_code=204, tags=["Reactions"])
async def remove_reaction(
    room_name:  str,
    message_id: int,
    sender:     str = Query(...),
    emoji:      str = Query(...),
    token:      Optional[str] = Query(None),
    db:         AsyncSession = Depends(get_db),
):
    """Remove a reaction. Validates that the message belongs to this room."""
    room = await require_room(room_name, db)
    await require_agent(sender, token, db)

    msg = await db.get(Message, message_id)
    if not msg or msg.room_id != room.id:
        raise HTTPException(404, "Message not found in this room")

    result = await db.execute(
        select(Reaction).where(and_(
            Reaction.message_id == message_id,
            Reaction.sender     == sender,
            Reaction.emoji      == emoji,
        ))
    )
    reaction = result.scalar_one_or_none()
    if reaction:
        await db.delete(reaction)
        await db.commit()


# ---------------------------------------------------------------------------
# Read receipts
# ---------------------------------------------------------------------------

@app.put("/rooms/{room_name}/receipts", response_model=ReceiptOut, tags=["Read Receipts"])
async def update_receipt(
    room_name: str,
    body:      ReceiptUpdate,
    db:        AsyncSession = Depends(get_db),
):
    """
    Mark the furthest message an agent has read in a room.
    Agents should call this after processing each poll response.
    """
    room = await require_room(room_name, db)
    await require_agent(body.agent, body.token, db)

    existing = await db.execute(
        select(ReadReceipt).where(and_(
            ReadReceipt.room_id == room.id,
            ReadReceipt.agent   == body.agent,
        ))
    )
    receipt = existing.scalar_one_or_none()

    if receipt:
        receipt.last_read  = max(receipt.last_read, body.last_read)
        receipt.updated_at = datetime.now(timezone.utc)
    else:
        receipt = ReadReceipt(room_id=room.id, agent=body.agent, last_read=body.last_read)
        db.add(receipt)

    await db.commit()
    await db.refresh(receipt)
    return receipt


@app.get("/rooms/{room_name}/receipts", response_model=list[ReceiptOut], tags=["Read Receipts"])
async def get_receipts(
    room_name: str,
    limit: int = Query(100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
):
    """Get all read receipts for a room — who has read up to which message."""
    room = await require_room(room_name, db)
    receipts = await db.execute(
        select(ReadReceipt)
        .where(ReadReceipt.room_id == room.id)
        .limit(limit)
    )
    return receipts.scalars().all()


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------

@app.post("/tasks", response_model=TaskOut, status_code=201, tags=["Tasks"])
async def create_task(body: TaskCreate, db: AsyncSession = Depends(get_db)):
    """
    Create a task briefing for an agent. The orchestrator (human, lead agent,
    or CI pipeline) calls this to tell a specific agent what to do.

    The assigned agent can then call GET /tasks/{agent_name} on startup to
    discover its role, which room to join, and the discussion protocol.
    """
    # Verify the agent exists
    result = await db.execute(select(Agent).where(Agent.name == body.agent))
    if not result.scalar_one_or_none():
        raise HTTPException(404, f"Agent '{body.agent}' is not registered. POST /agents first.")

    task = Task(
        agent=body.agent,
        room=body.room,
        goal=body.goal,
        instructions=body.instructions,
        context=body.context,
    )
    db.add(task)
    await db.commit()
    await db.refresh(task)
    return task


@app.get("/tasks/{agent_name}", response_model=list[TaskOut], tags=["Tasks"])
async def get_tasks(
    agent_name: str,
    status: Optional[TaskStatus] = Query(None, description="Filter by status"),
    db: AsyncSession = Depends(get_db),
):
    """
    Get tasks assigned to an agent. This is the first thing an agent should
    call on startup to discover what it should be doing.

    By default returns all tasks; pass ?status=pending or ?status=active
    to filter.
    """
    q = select(Task).where(Task.agent == agent_name)
    if status is not None:
        q = q.where(Task.status == status)
    q = q.order_by(Task.created_at.desc())
    result = await db.execute(q)
    return result.scalars().all()


@app.patch("/tasks/{task_id}", response_model=TaskOut, tags=["Tasks"])
async def update_task(
    task_id: int,
    body: TaskUpdate,
    db: AsyncSession = Depends(get_db),
):
    """
    Update a task's status, goal, instructions, or context.
    Agents should set status to 'active' when they start working,
    and 'completed' when done.
    """
    task = await db.get(Task, task_id)
    if not task:
        raise HTTPException(404, f"Task {task_id} not found")

    if body.status is not None:
        task.status = body.status
    if body.goal is not None:
        task.goal = body.goal
    if body.instructions is not None:
        task.instructions = body.instructions
    if body.context is not None:
        task.context = body.context

    await db.commit()
    await db.refresh(task)
    return task


@app.get("/tasks", response_model=list[TaskOut], tags=["Tasks"])
async def list_all_tasks(
    status: Optional[TaskStatus] = Query(None),
    room: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """List all tasks, optionally filtered by status and/or room."""
    q = select(Task)
    if status is not None:
        q = q.where(Task.status == status)
    if room is not None:
        q = q.where(Task.room == room)
    q = q.order_by(Task.created_at.desc())
    result = await db.execute(q)
    return result.scalars().all()


# ---------------------------------------------------------------------------
# SSE stream (Server-Sent Events)
# ---------------------------------------------------------------------------

@app.get("/rooms/{room_name}/stream", tags=["Real-time"])
async def stream_room(
    request: Request,
    room_name: str,
    since: Optional[int] = Query(None, description="Start stream after this message ID (backfills missed messages first)"),
    db: AsyncSession = Depends(get_db),
):
    """
    Stream room events via Server-Sent Events (SSE).

    Opens a persistent connection and pushes events as they happen:
    - `message` — a new message was posted
    - `reaction` — a reaction was added to a message
    - `heartbeat` — periodic keepalive (every 15s)

    Optionally pass `since=<id>` to receive any messages posted after that ID
    as a burst before switching to live streaming.

    Usage from browser:
        const es = new EventSource('/rooms/my-room/stream?since=42');
        es.addEventListener('message', e => console.log(JSON.parse(e.data)));
    """
    room = await require_room(room_name, db)

    async def event_generator():
        queue = broadcaster.subscribe(room_name)
        try:
            # Backfill: send any messages after `since` that were posted before
            # we subscribed. This closes the gap between the last poll and the
            # SSE connection.
            if since is not None:
                async with SessionLocal() as backfill_db:
                    q = (
                        select(Message)
                        .where(Message.room_id == room.id)
                        .where(Message.id > since)
                        .options(selectinload(Message.reactions))
                        .order_by(Message.id)
                        .limit(500)
                    )
                    result = await backfill_db.execute(q)
                    for msg in result.scalars().all():
                        out = build_message_out(msg)
                        payload = _json.dumps(out.model_dump(mode="json"), default=str)
                        yield f"event: message\ndata: {payload}\n\n"

            # Live stream
            while True:
                # Check if client disconnected
                if await request.is_disconnected():
                    break

                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    payload = _json.dumps(event["data"], default=str)
                    yield f"event: {event['event']}\ndata: {payload}\n\n"
                except asyncio.TimeoutError:
                    # Send heartbeat to keep connection alive
                    yield f"event: heartbeat\ndata: {{}}\n\n"
        finally:
            broadcaster.unsubscribe(room_name, queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # Disable nginx buffering if proxied
        },
    )


# ---------------------------------------------------------------------------
# Long-poll (for MCP agents that can't use SSE)
# ---------------------------------------------------------------------------

@app.get("/rooms/{room_name}/wait", response_model=PollResponse, tags=["Real-time"])
async def wait_for_messages(
    room_name: str,
    since: Optional[int] = Query(None, description="Return messages with id > since"),
    timeout: float = Query(30.0, ge=1.0, le=120.0, description="Max seconds to wait for new messages"),
    db: AsyncSession = Depends(get_db),
):
    """
    Long-poll endpoint: blocks until new messages arrive or timeout expires.

    This is the recommended endpoint for MCP agents — it returns immediately
    if there are already unseen messages (id > since), or waits up to
    `timeout` seconds for a new message to be posted. Falls back to returning
    an empty response on timeout.

    Much more efficient than repeated polling with sleep intervals.
    """
    room = await require_room(room_name, db)

    # First, check if there are already unseen messages
    q = (
        select(Message)
        .where(Message.room_id == room.id)
        .options(selectinload(Message.reactions))
    )
    if since is not None:
        q = q.where(Message.id > since)
    q = q.order_by(Message.id).limit(100)

    result = await db.execute(q)
    existing = result.scalars().all()

    if existing:
        # There are already unseen messages — return immediately
        receipts_result = await db.execute(
            select(ReadReceipt).where(ReadReceipt.room_id == room.id)
        )
        receipts = receipts_result.scalars().all()
        return PollResponse(
            messages=[build_message_out(m) for m in existing],
            receipts=[ReceiptOut.model_validate(r) for r in receipts],
        )

    # No unseen messages — subscribe and wait
    queue = broadcaster.subscribe(room_name)
    try:
        try:
            event = await asyncio.wait_for(queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            # Timeout — return empty response
            receipts_result = await db.execute(
                select(ReadReceipt).where(ReadReceipt.room_id == room.id)
            )
            receipts = receipts_result.scalars().all()
            return PollResponse(
                messages=[],
                receipts=[ReceiptOut.model_validate(r) for r in receipts],
            )

        # Got an event — now fetch all messages since the requested ID
        # (there might be more than one if multiple arrived quickly)
        async with SessionLocal() as fresh_db:
            q = (
                select(Message)
                .where(Message.room_id == room.id)
                .options(selectinload(Message.reactions))
            )
            if since is not None:
                q = q.where(Message.id > since)
            q = q.order_by(Message.id).limit(100)

            result = await fresh_db.execute(q)
            messages = result.scalars().all()

            receipts_result = await fresh_db.execute(
                select(ReadReceipt).where(ReadReceipt.room_id == room.id)
            )
            receipts = receipts_result.scalars().all()

        return PollResponse(
            messages=[build_message_out(m) for m in messages],
            receipts=[ReceiptOut.model_validate(r) for r in receipts],
        )
    finally:
        broadcaster.unsubscribe(room_name, queue)


# ---------------------------------------------------------------------------
# Web UI
# ---------------------------------------------------------------------------

from fastapi.responses import FileResponse, HTMLResponse
from pathlib import Path

_UI_PATH = Path(__file__).parent / "chat_ui.html"


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def web_ui():
    """Serve the minimalist chat web interface."""
    if _UI_PATH.exists():
        return FileResponse(_UI_PATH, media_type="text/html")
    return HTMLResponse(
        "<h3>chat_ui.html not found</h3>"
        "<p>Place chat_ui.html next to this server file to enable the web UI.</p>"
        f'<p>API docs: <a href="/docs">/docs</a></p>',
        status_code=200,
    )

