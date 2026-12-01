"""
Returns-desk demo: HANDOFFS between agents + a CUSTOM WORKFLOW
that mixes deterministic (plain Python) and agentic (LLM) steps.

Three kinds of steps: DETERMINISTIC (plain Python), LLM (a single model call that
only fills a value) and AGENT (a tool-calling loop that also decides where control goes).

Two kinds of transitions appear in this graph, and telling them apart is the point
of the demo:

  CODE-DECIDED   -> a Python routing function picks the next node
                    (route_entry, route_after_guardrail)
  AGENT-DECIDED  -> an LLM calls a handoff tool that returns
                    Command(goto=..., graph=Command.PARENT), moving control
                    to another agent or to a deterministic step
                    (transfer_to_*, submit_resolution)

Flow
----
  START
    └─► reason_classifier       [LLM]            ONE structured LLM call: free text -> reason label
    └─► intake_validator        [deterministic]  order-ID regex + DB lookup, completeness check
          └─► route_entry       [deterministic]  missing info -> END
                                                  reason "Other" -> escalate
                                                  else -> state["active_agent"]
  returns_agent                 [agent]          explains policy; can hand off to
                                                  retention_agent / human, or submit
  retention_agent               [agent]          tries to keep the customer (exchange,
                                                  discount); can hand back / to human / submit
  policy_guardrail              [deterministic]  hard business rules the LLM cannot override
  execute_resolution            [deterministic]  mock refund / exchange API
  escalate                      [deterministic]  mock CRM ticket

`active_agent` is stored in the checkpointed state, so the customer's NEXT message
goes straight to whichever agent currently owns the conversation.
"""

import re
from typing import Literal, NotRequired, Optional

from dotenv import load_dotenv
from pydantic import BaseModel, Field
from langchain.agents import AgentState, create_agent
from langchain.agents.middleware import ModelRequest, dynamic_prompt
from langchain.tools import ToolRuntime, tool
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

load_dotenv()

# ==========================================
# Mock "database" + business rules (deterministic data)
# ==========================================
ORDERS = {
    "123456": {"item": "Trail running shoes", "price": 89.0, "days_since_delivery": 12},
    "234567": {"item": "Noise-cancelling headphones", "price": 349.0, "days_since_delivery": 5},
    "345678": {"item": "Wool winter coat", "price": 180.0, "days_since_delivery": 41},
}

RETURN_WINDOW_DAYS = 30
MAX_AUTO_REFUND = 300.0

ReasonLabel = Literal["Damaged Item", "Incorrect Size", "Wrong Item Shipped", "Other"]

AGENT_NODES = ("returns_agent", "retention_agent")
NODE_KIND = {
    "reason_classifier": "llm",
    "intake_validator": "deterministic",
    "returns_agent": "agent",
    "retention_agent": "agent",
    "policy_guardrail": "deterministic",
    "execute_resolution": "deterministic",
    "escalate": "deterministic",
}


# ==========================================
# State (shared by the parent graph and both agents)
# ==========================================
class ReturnState(AgentState):
    order_id: NotRequired[Optional[str]]
    order: NotRequired[Optional[dict]]
    return_reason: NotRequired[Optional[str]]
    flow_stage: NotRequired[str]                  # collecting_info | with_agents | resolved
    active_agent: NotRequired[Optional[str]]      # who owns the conversation right now
    resolution: NotRequired[Optional[str]]        # refund | exchange | escalate
    escalation_reason: NotRequired[Optional[str]]
    guardrail_note: NotRequired[Optional[str]]


llm = ChatGoogleGenerativeAI(model="gemini-flash-lite-latest")


def _last_human_text(state: ReturnState) -> str:
    for msg in reversed(state.get("messages", [])):
        if isinstance(msg, HumanMessage):
            return msg.content if isinstance(msg.content, str) else str(msg.content)
    return ""


def _handoff_messages(runtime: ToolRuntime, note: str) -> list:
    """The AI message that made the tool call + a matching ToolMessage.
    Both must go to the parent graph, or the next model call sees a tool call
    without its result."""
    return [
        runtime.state["messages"][-1],
        ToolMessage(content=note, tool_call_id=runtime.tool_call_id),
    ]


# ==========================================
# NODE: LLM reason classifier (single structured LLM call, NOT an agent)
# ==========================================
class ReasonOutput(BaseModel):
    reason: Optional[ReasonLabel] = Field(
        description="The customer's reason for returning the item, or null if the message "
                    "does not say why they are returning it."
    )


def classify_reason(text: str) -> Optional[str]:
    """One LLM call with structured output: no tools, no loop, no control over the flow.
    The LLM only fills a slot; the deterministic validator decides what happens next."""
    classifier = llm.with_structured_output(ReasonOutput)
    try:
        result: ReasonOutput = classifier.invoke([
            ("system",
             "Classify why the customer wants to return an item. Map paraphrases to the closest label "
             "(e.g. 'the zipper fell off' -> Damaged Item, 'runs small' -> Incorrect Size, "
             "'I got a blue one instead of red' -> Wrong Item Shipped). "
             "Use 'Other' only for a real reason that fits none of the labels. "
             "Return null if the message gives no reason at all (e.g. greetings, just an order number)."),
            ("user", text),
        ])
        return result.reason
    except Exception as e:  # LLM failure must not break the workflow
        print(f"   ↳ reason_classifier failed, leaving slot empty: {e}")
        return None


def reason_classifier(state: ReturnState):
    if state.get("flow_stage", "collecting_info") != "collecting_info" or state.get("return_reason"):
        return {}  # nothing to classify -> no LLM call
    reason = classify_reason(_last_human_text(state))
    return {"return_reason": reason} if reason else {}


# ==========================================
# NODE: Deterministic intake validator
# ==========================================
def intake_validator(state: ReturnState):
    stage = state.get("flow_stage", "collecting_info")
    if stage != "collecting_info":
        return {}  # slots are frozen once agents own the conversation

    text = _last_human_text(state)
    order_id = state.get("order_id")
    reason = state.get("return_reason")
    update: dict = {}

    if not order_id:
        match = re.search(r"#?\b(\d{6})\b", text)
        if match:
            if match.group(1) in ORDERS:
                order_id = match.group(1)
                update["order_id"] = order_id
                update["order"] = ORDERS[order_id]
            else:
                update["messages"] = [AIMessage(
                    name="intake_validator",
                    content=f"I couldn't find order #{match.group(1)}. Please double-check the 6-digit order ID.",
                )]
                return update

    # return_reason was already filled (or not) by the LLM reason_classifier node.
    if order_id and reason:
        update["flow_stage"] = "with_agents"
        update["active_agent"] = "returns_agent"
        return update

    if not order_id and not reason:
        ask = "To start your return, please send your 6-digit order ID and tell me why you're returning the item."
    elif not order_id:
        ask = f"Thanks, I've noted the reason ({reason}). What's your 6-digit order ID?"
    else:
        ask = (f"Found order #{order_id} ({ORDERS[order_id]['item']}). Why are you returning it? "
               "(damaged, wrong size, wrong item, or other)")
    update["messages"] = [AIMessage(name="intake_validator", content=ask)]
    return update


def route_entry(state: ReturnState) -> str:
    """CODE-DECIDED routing at the start of every turn."""
    stage = state.get("flow_stage", "collecting_info")
    if stage == "resolved" or stage == "collecting_info":
        return END
    if state.get("return_reason") == "Other" and not state.get("resolution"):
        return "escalate"
    # Persisted handoff: resume with whichever agent owns the conversation.
    return state.get("active_agent") or "returns_agent"


# ==========================================
# TOOLS
# ==========================================
@tool
def check_return_policy(runtime: ToolRuntime) -> str:
    """Check the store's return policy for the current order (deterministic lookup)."""
    order = runtime.state.get("order") or {}
    days = order.get("days_since_delivery", 0)
    lines = [
        f"Return window: {RETURN_WINDOW_DAYS} days. This order was delivered {days} days ago "
        f"-> {'INSIDE' if days <= RETURN_WINDOW_DAYS else 'OUTSIDE'} the window.",
        f"Refunds above ${MAX_AUTO_REFUND:.0f} need human approval. Item price: ${order.get('price', 0):.2f}.",
        "Exchanges are always free of charge.",
    ]
    return "\n".join(lines)


@tool
def transfer_to_retention_agent(runtime: ToolRuntime) -> Command:
    """Hand the conversation to the retention specialist. Use when the customer is unhappy,
    hesitant, or might accept an exchange or a discount instead of a refund."""
    return Command(
        goto="retention_agent",
        graph=Command.PARENT,
        update={
            "active_agent": "retention_agent",
            "messages": _handoff_messages(runtime, "Transferred to retention_agent."),
        },
    )


@tool
def transfer_to_returns_agent(runtime: ToolRuntime) -> Command:
    """Hand the conversation back to the returns agent. Use when the customer declines
    retention offers and just wants a standard refund."""
    return Command(
        goto="returns_agent",
        graph=Command.PARENT,
        update={
            "active_agent": "returns_agent",
            "messages": _handoff_messages(runtime, "Transferred to returns_agent."),
        },
    )


@tool
def transfer_to_human(reason: str, runtime: ToolRuntime) -> Command:
    """Escalate to a human support specialist. Use when the customer explicitly asks for a
    human, is very upset, or the case falls outside what you can resolve."""
    return Command(
        goto="escalate",
        graph=Command.PARENT,
        update={
            "resolution": "escalate",
            "escalation_reason": f"Requested by agent: {reason}",
            "messages": _handoff_messages(runtime, "Escalated to a human."),
        },
    )


@tool
def submit_resolution(resolution: Literal["refund", "exchange"], runtime: ToolRuntime) -> Command:
    """Submit the resolution the customer has EXPLICITLY agreed to. Only call this after
    the customer said yes. The policy guardrail will verify it before it is executed."""
    return Command(
        goto="policy_guardrail",
        graph=Command.PARENT,
        update={
            "resolution": resolution,
            "messages": _handoff_messages(runtime, f"Submitted '{resolution}' for policy check."),
        },
    )


# ==========================================
# AGENTS (each is a full tool-calling agent)
# ==========================================
def _order_context(state: ReturnState) -> str:
    order = state.get("order") or {}
    return (
        f"Order #{state.get('order_id')}: {order.get('item')} (${order.get('price', 0):.2f}), "
        f"delivered {order.get('days_since_delivery')} days ago. "
        f"Return reason: {state.get('return_reason')}."
    )


RULES = (
    "Rules: keep replies short (1-3 sentences) and conversational. "
    "Never claim a refund or exchange is processed; only submit_resolution can do that, and only "
    "after the customer explicitly agrees. When you call a transfer_* or submit_resolution tool, "
    "call it ALONE (no other tool in the same turn)."
)


@dynamic_prompt
def returns_prompt(request: ModelRequest) -> str:
    return (
        "You are the RETURNS agent of an online store. "
        f"{_order_context(request.state)}\n"
        "Use check_return_policy before proposing anything. Offer the standard resolution "
        "(refund for damaged/wrong items, exchange for size issues) and ask whether the customer agrees. "
        "If the customer is unhappy, hesitant, or wants something better, use transfer_to_retention_agent. "
        "If they ask for a human, use transfer_to_human.\n" + RULES
    )


@dynamic_prompt
def retention_prompt(request: ModelRequest) -> str:
    return (
        "You are the RETENTION specialist. The returns agent just handed this customer to you; "
        "read the conversation so far and continue it naturally (do not re-introduce the whole case). "
        f"{_order_context(request.state)}\n"
        "Try to keep the customer: offer a free exchange plus a 15% discount code RECOVER15. "
        "If they accept, call submit_resolution('exchange'). If they insist on a refund, use "
        "transfer_to_returns_agent. If they want a human, use transfer_to_human.\n" + RULES
    )


def build_agents(model):
    returns_agent = create_agent(
        model,
        tools=[check_return_policy, transfer_to_retention_agent, transfer_to_human, submit_resolution],
        middleware=[returns_prompt],
        state_schema=ReturnState,
        name="returns_agent",
    )
    retention_agent = create_agent(
        model,
        tools=[transfer_to_returns_agent, transfer_to_human, submit_resolution],
        middleware=[retention_prompt],
        state_schema=ReturnState,
        name="retention_agent",
    )
    return returns_agent, retention_agent


# ==========================================
# NODE: Deterministic policy guardrail
# ==========================================
def policy_guardrail(state: ReturnState):
    """Business rules live in code, not in the prompt. The agent can REQUEST a
    resolution, but this node decides whether it may be executed."""
    order = state.get("order") or {}
    resolution = state.get("resolution")

    if order.get("days_since_delivery", 0) > RETURN_WINDOW_DAYS:
        note = (f"Blocked: delivered {order['days_since_delivery']} days ago "
                f"(window is {RETURN_WINDOW_DAYS} days). Needs human review.")
        return {"guardrail_note": note, "resolution": "escalate", "escalation_reason": note}

    if resolution == "refund" and order.get("price", 0) > MAX_AUTO_REFUND:
        note = (f"Blocked: refund of ${order['price']:.2f} exceeds the ${MAX_AUTO_REFUND:.0f} "
                "auto-approval limit. Needs human approval.")
        return {"guardrail_note": note, "resolution": "escalate", "escalation_reason": note}

    return {"guardrail_note": f"Approved: '{resolution}' is within policy."}


def route_after_guardrail(state: ReturnState) -> str:
    """CODE-DECIDED routing after the guardrail."""
    return "escalate" if state.get("resolution") == "escalate" else "execute_resolution"


# ==========================================
# NODES: Deterministic executors (mock APIs)
# ==========================================
def execute_resolution(state: ReturnState):
    order_id = state.get("order_id")
    item = (state.get("order") or {}).get("item")
    if state.get("resolution") == "exchange":
        text = (f"✅ **Exchange created.** A replacement {item} for order #{order_id} ships within "
                "2 business days, with a free return label. Discount code RECOVER15 is active on your account.")
    else:
        text = (f"✅ **Refund processed.** A full refund for order #{order_id} has been issued. "
                "Expect the credit in 3-5 business days.")
    return {
        "messages": [AIMessage(name="execute_resolution", content=text)],
        "flow_stage": "resolved",
        "active_agent": None,
    }


def escalate(state: ReturnState):
    reason = state.get("escalation_reason") or f"Return reason: {state.get('return_reason')}"
    text = (f"📧 **Support ticket created** for order #{state.get('order_id')}. "
            f"A human specialist will contact you by email shortly.\n\n_Reason: {reason}_")
    return {
        "messages": [AIMessage(name="escalate", content=text)],
        "resolution": "escalate",
        "flow_stage": "resolved",
        "active_agent": None,
    }


# ==========================================
# BUILD THE GRAPH
# ==========================================
def build_graph(model, checkpointer=None):
    returns_agent, retention_agent = build_agents(model)

    def call_returns_agent(state: ReturnState):
        return returns_agent.invoke(state)

    def call_retention_agent(state: ReturnState):
        return retention_agent.invoke(state)

    builder = StateGraph(ReturnState)
    builder.add_node("reason_classifier", reason_classifier)
    builder.add_node("intake_validator", intake_validator)
    # `destinations` declares where the handoff tools may jump (used for the graph drawing).
    builder.add_node("returns_agent", call_returns_agent,
                     destinations=("retention_agent", "escalate", "policy_guardrail", END))
    builder.add_node("retention_agent", call_retention_agent,
                     destinations=("returns_agent", "escalate", "policy_guardrail", END))
    builder.add_node("policy_guardrail", policy_guardrail)
    builder.add_node("execute_resolution", execute_resolution)
    builder.add_node("escalate", escalate)

    builder.add_edge(START, "reason_classifier")
    builder.add_edge("reason_classifier", "intake_validator")
    builder.add_conditional_edges(
        "intake_validator", route_entry,
        ["returns_agent", "retention_agent", "escalate", END],
    )
    # If an agent just replies to the customer (no handoff), the turn ends.
    builder.add_edge("returns_agent", END)
    builder.add_edge("retention_agent", END)
    builder.add_conditional_edges(
        "policy_guardrail", route_after_guardrail, ["execute_resolution", "escalate"]
    )
    builder.add_edge("execute_resolution", END)
    builder.add_edge("escalate", END)

    return builder.compile(checkpointer=checkpointer or MemorySaver())


graph = build_graph(llm)


# ==========================================
# API used by the frontend
# ==========================================
def _config(thread_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id}}


def stream(text: str, thread_id: str):
    """Yields (node_name, update) for every node that ran in this turn."""
    for chunk in graph.stream(
        {"messages": [HumanMessage(content=text)]},
        config=_config(thread_id),
        stream_mode="updates",
    ):
        for node, update in chunk.items():
            yield node, update or {}


def get_state(thread_id: str) -> dict:
    snapshot = graph.get_state(_config(thread_id))
    return snapshot.values if snapshot else {}


def clear_state(thread_id: str):
    """Start over with a fresh checkpoint history (the frontend switches to a new thread id)."""
    graph.checkpointer.delete_thread(thread_id)


def save_graph_png():
    graph.get_graph().draw_mermaid_png(output_file_path="graph.png")


if __name__ == "__main__":
    save_graph_png()
