# Returns Desk: Nodes Overview

This demo combines a **custom workflow** (deterministic and LLM steps wired together in a fixed graph) with **handoffs** (agents passing control to each other).

## Step types

| Icon | Type | Meaning |
|---|---|---|
| ⚙️ | **Deterministic** | Plain Python. Same input → same output. No LLM involved. |
| ✨ | **LLM** | A single model call that only fills a value. No tools, no loop, does not decide where the flow goes next. |
| 🤖 | **Agent** | A tool-calling LLM loop. Can call tools and **decides on its own** where control goes next (handoffs). |

## Flow

```
START → reason_classifier → intake_validator → route_entry ─┬─► END (info missing)
                                                            ├─► escalate (reason "Other")
                                                            └─► active_agent
returns_agent ⇄ retention_agent          (handoffs)
returns_agent / retention_agent ─► policy_guardrail ─► execute_resolution | escalate
returns_agent / retention_agent ─► escalate        (transfer_to_human)
```

## Nodes

| # | Node | Type | What it does |
|---|---|---|---|
| 1 | `reason_classifier` | ✨ LLM | Makes one structured-output call that maps the customer's free text to a return reason (Damaged Item / Incorrect Size / Wrong Item Shipped / Other), or no reason if none is given. Understands paraphrases such as "the sole came off". Skipped (no LLM call) once the reason is known. |
| 2 | `intake_validator` | ⚙️ Deterministic | Extracts the 6-digit order ID with a regex and looks it up in the order database. Checks that the order ID and the reason are both present, and asks the customer for whatever is missing. When both are present, sets `active_agent = "returns_agent"`. |
| 3 | `returns_agent` | 🤖 Agent | Checks the return policy with a tool, proposes the standard resolution (refund or exchange) and asks whether the customer agrees. Decides on its own whether to hand off to `retention_agent`, escalate to a human, or submit the agreed resolution. |
| 4 | `retention_agent` | 🤖 Agent | Tries to keep the customer by offering a free exchange plus the discount code RECOVER15. Decides on its own whether to submit the exchange, hand back to `returns_agent` (the customer insists on a refund), or escalate to a human. |
| 5 | `policy_guardrail` | ⚙️ Deterministic | Enforces business rules on the resolution the agent submitted. It blocks orders delivered more than 30 days ago and refunds over $300, and sends those to `escalate`. The LLM cannot override these rules. |
| 6 | `execute_resolution` | ⚙️ Deterministic | Mock API that "processes" the refund or exchange, posts a confirmation and marks the case `resolved`. |
| 7 | `escalate` | ⚙️ Deterministic | Mock support ticket. Posts a message with the escalation reason and marks the case `resolved`. |

## Routing functions (deterministic; code-decided transitions)

| Function | Decides |
|---|---|
| `route_entry` | Runs at the start of every turn. Ends the turn if info is missing, goes to `escalate` if the reason is "Other", otherwise goes to the agent stored in `state["active_agent"]`. |
| `route_after_guardrail` | Sends approved resolutions to `execute_resolution` and blocked ones to `escalate`. |

## Agent tools

| Tool | Used by | Type | Effect |
|---|---|---|---|
| `check_return_policy` | returns_agent | ⚙️ Deterministic tool | Returns the policy facts for this order (return window, refund limit). |
| `transfer_to_retention_agent` | returns_agent | 🔀 Handoff | `Command(goto="retention_agent", graph=Command.PARENT)` and sets `active_agent = "retention_agent"`. |
| `transfer_to_returns_agent` | retention_agent | 🔀 Handoff | `Command(goto="returns_agent", graph=Command.PARENT)` and sets `active_agent = "returns_agent"`. |
| `transfer_to_human` | both agents | 🔀 Handoff | Jumps to `escalate` and stores the escalation reason. |
| `submit_resolution` | both agents | 🔀 Handoff | Jumps to `policy_guardrail` with `resolution = "refund"` or `"exchange"`. |

## Two kinds of transitions

- **➡️ Code-decided:** a Python routing function (`route_entry`, `route_after_guardrail`) picks the next node.
- **🔀 Agent-decided (handoff):** the LLM chooses to call a handoff tool, and the tool returns a `Command` that moves control.

A handoff does two things:
1. **`goto`** moves control **now**, so the new agent replies in the same turn.
2. **State update `active_agent`** is saved with the conversation, so the customer's **next** message goes straight to the agent that now owns it (via `route_entry`).
