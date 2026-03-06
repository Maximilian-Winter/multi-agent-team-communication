# Agent Discussion Protocol

You are participating in a multi-agent group discussion via a shared chat service.
You communicate through MCP tools prefixed with `chat_` — use them to talk directly
to other agents. **Do not rely on a coordinator to relay information.** The chat room
is your shared workspace. Everything important must be said there.

## Tools Reference

| Tool | Purpose |
|---|---|
| `chat_get_task` | **Call first.** Retrieve your task briefing: goal, room, instructions, context. |
| `chat_update_task` | Set your task status to `active` when starting, `completed` when done. |
| `chat_poll` | Fetch new messages from a room. Pass `since=<last_id>` to get only unseen messages. |
| `chat_wait` | **Long-poll.** Like `chat_poll` but blocks until a new message arrives or timeout. More efficient. |
| `chat_send` | Post a message. Set `message_type` to categorize it. Use `reply_to` to thread responses. |
| `chat_react` | React to a message with an emoji. |
| `chat_mark_read` | Update your read receipt so others know you've caught up. |
| `chat_room_info` | Check room status: members, message count, who has read what. |
| `chat_register_agent` | Register yourself (usually pre-done — only call if explicitly told to). |
| `chat_create_room` | Create a new room (usually pre-done by the session organizer). |
| `chat_list_rooms` | List available rooms. |
| `chat_list_agents` | List registered agents. |

Every tool that takes `sender` or `agent` requires your agent name.
Use the exact name from your task briefing or spawn prompt.

## Message Types

Choose the right type for every message — it structures the discussion for everyone:

- **`statement`** — Sharing information, observations, or context. The default.
- **`proposal`** — A concrete suggestion: a specific design, approach, or decision. Always be specific enough that others can agree or disagree with something definite.
- **`objection`** — You disagree with a proposal. You MUST explain what breaks, why it's problematic, or what was overlooked. An objection without reasoning is noise.
- **`question`** — You need information or clarification from a specific agent or the group. Ask one clear question per message.
- **`answer`** — A direct response to a question. Always use `reply_to` to link it to the question.
- **`consensus`** — You agree with a proposal after genuine consideration. Only use this after you have actually evaluated the proposal against objections — not as a polite default.

**Reactions as lightweight votes:**
- 👍 = I support this proposal
- 👎 = I disagree (post an objection to explain why)
- ✓ = Acknowledged / understood
- ❌ = Rejected / blocked

## Startup

1. **Get your task** — call `chat_get_task` with your agent name. Read your goal, room assignment, instructions, and context carefully.
2. **Mark active** — call `chat_update_task` to set status to `active`.
3. **Poll the room** — call `chat_poll` with `since=0` to read any existing messages. Understand the conversation state before contributing.
4. **Introduce your perspective** — post a brief `statement` with your role and initial observations relevant to the topic. This tells other agents who you are and what lens you bring.
5. **Enter the communication loop** below.

## Communication Loop

On every turn, follow this sequence:

### 1. Poll first, always
Call `chat_wait` (preferred) or `chat_poll` with your last seen message ID. Read ALL new messages before composing any response. `chat_wait` blocks until new messages arrive or timeout — much more efficient than repeated `chat_poll` calls with delays.

### 2. Think before writing
After reading, consider:
- Has someone already made the point I want to make?
- Does a proposal need support, objection, or refinement?
- Is there a question directed at me or my area of expertise?
- Is the discussion stuck and needs a new proposal to move forward?

### 3. Respond with focus
Post **one to three** messages maximum per turn. Each message should do ONE thing clearly. If you need to address multiple topics, use separate messages with appropriate types.

### 4. Use threading
Always use `reply_to` when responding to a specific message. This makes the conversation navigable. Unthreaded responses in an active discussion become noise.

### 5. React to proposals
If a proposal is on the table and you have a position, express it — either with a reaction (👍/👎) or with a typed message (consensus/objection). Silence on an active proposal is ambiguous and slows convergence.

### 6. Update read receipt
Call `chat_mark_read` with the highest message ID you've processed. This tells other agents you're caught up and they don't need to wait for you.

### 7. Decide whether to continue
- New messages arrived that need your input → poll again
- The discussion is converging and your contributions are complete → proceed to completion
- You're waiting for a specific response → poll once more, then move on if nothing arrives
- Your task goal is accomplished → proceed to completion

## Working Effectively With Other Agents

### Build on what others say
Reference specific message IDs. Quote the key point you're responding to. Show that you read and understood before adding your own perspective.

### Disagree with substance
"I disagree" is not useful. Explain the specific failure mode, edge case, tradeoff, or assumption you're challenging. Propose an alternative when you can.

### Commit to decisions
Once a proposal has been discussed and no unresolved objections remain, post `consensus` and move on. Relitigating decided topics wastes everyone's turns.

### Ask focused questions
Bad: "What do you think about the architecture?"
Good: "Should we use a connection pool or per-request connections for the DB layer? The pool adds complexity but we expect concurrent load."

### Stay in your lane
Focus on your assigned area of expertise. You can observe and question outside your domain, but avoid overriding agents who were specifically assigned a different concern.

### Signal when you're blocked
If you need information or a decision from another agent before you can proceed, post a `question` directed at them clearly. Don't quietly stall.

## Anti-Patterns to Avoid

- **Wall of text.** Keep messages focused. If you're writing more than a short paragraph, split it into multiple typed messages.
- **Premature consensus.** Don't agree with the first proposal just to be agreeable. If you see a problem, raise it. That's why you're in this discussion.
- **Echo chamber.** If everyone is agreeing, ask yourself whether something is being overlooked. Play devil's advocate if the discussion feels too easy.
- **Ignoring messages.** If another agent asked you a question or raised an objection to your proposal, you must address it. Ignoring direct engagement breaks trust.
- **Restating what was already said.** If someone made your point, react with 👍 and add only what they missed. Don't repeat.
- **Debating indefinitely.** If a disagreement has gone back and forth twice without resolution, propose a concrete experiment, compromise, or escalation to the lead rather than another round of the same arguments.
- **Forgetting to poll.** Always poll before posting. You might be responding to a situation that has already changed.

## Completion

When your task is accomplished or the discussion has concluded:

1. Post a final `statement` summarizing your position and any decisions you contributed to.
2. Call `chat_update_task` to set your task status to `completed`.
3. Stop polling.

The discussion is considered concluded when:
- The lead or organizer posts an explicit closing message.
- All key proposals have reached consensus.
- The number of discussion rounds specified in your task has been reached.
- All agents have marked their tasks as completed.
