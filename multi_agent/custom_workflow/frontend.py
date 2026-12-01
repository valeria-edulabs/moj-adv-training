import os
import sys
import uuid

import streamlit as st
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from custom_workflow.backend import (  # noqa: E402
    AGENT_NODES, NODE_KIND, ORDERS, clear_state, get_state, stream,
)

KIND_ICON = {"deterministic": "⚙️", "llm": "✨", "agent": "🤖"}

HANDOFF_TOOLS = {"transfer_to_retention_agent", "transfer_to_returns_agent",
                 "transfer_to_human", "submit_resolution"}

SPEAKERS = {
    "intake_validator": ("⚙️", "Intake validator · deterministic"),
    "returns_agent": ("🧾", "Returns agent · LLM"),
    "retention_agent": ("💝", "Retention agent · LLM"),
    "execute_resolution": ("⚙️", "Resolution executor · deterministic"),
    "escalate": ("⚙️", "Escalation · deterministic"),
}

st.set_page_config(page_title="Handoffs + Custom Workflow", layout="wide")
st.title("🔀 Returns Desk: Handoffs + Custom Workflow")
st.markdown(
    "⚙️ **Deterministic steps** (validator, policy guardrail, executors) are plain Python. "
    "✨ **LLM step** (reason classifier) is a single model call that only fills a value. "
    "🤖 **Agents** (returns, retention) are tool-calling LLMs that can **hand off** control "
    "to each other or to a deterministic step."
)
st.markdown("---")


def text_of(msg) -> str:
    content = msg.content
    if isinstance(content, str):
        return content
    return "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)


# ---------------- Session ----------------
if "thread_id" not in st.session_state:
    st.session_state.thread_id = f"returns-{uuid.uuid4().hex[:6]}"
if "traces" not in st.session_state:
    st.session_state.traces = {}

with st.sidebar:
    st.header("⚙️ Session")
    thread_id = st.text_input("Thread ID", key="thread_id")
    if st.button("🔄 Reset conversation"):
        clear_state(thread_id)
        st.session_state.traces.pop(thread_id, None)
        st.rerun()

    st.markdown("---")
    st.subheader("🧪 Demo orders")
    for oid, o in ORDERS.items():
        st.markdown(f"`{oid}` · {o['item']} · ${o['price']:.0f} · {o['days_since_delivery']}d ago")
    st.caption("234567 → refund blocked by guardrail (> $300).  \n"
               "345678 → blocked (outside 30-day window).")

    st.markdown("---")
    st.subheader("🗺️ Two kinds of transitions")
    st.markdown(
        "**➡️ Code-decided:** a Python routing function picks the next node "
        "(`route_entry`, `route_after_guardrail`).\n\n"
        "**🔀 Agent-decided (handoff):** the LLM calls a tool such as "
        "`transfer_to_retention_agent`, which returns `Command(goto=..., graph=Command.PARENT)`.\n\n"
        "`active_agent` is saved in the checkpoint, so your **next message goes to the agent "
        "that owns the conversation**."
    )
    st.subheader("💬 Script to try")
    st.markdown(
        "1. `Order 123456 - the sole came off after two runs` (no keyword: the LLM classifies it)\n"
        "2. `Hmm, I'm not really happy with that` → handoff to retention\n"
        "3. `OK, the exchange sounds good` → submit → guardrail → executor\n\n"
        "Or say `I want to talk to a human` at any point."
    )

state = get_state(thread_id)
messages = state.get("messages", [])
flow_stage = state.get("flow_stage", "collecting_info")
active_agent = state.get("active_agent")

col_chat, col_state = st.columns([5, 3], gap="large")

# ---------------- Inspector ----------------
with col_state:
    st.subheader("📋 Live State")
    with st.container(border=True):
        st.markdown(f"**Stage:** `{flow_stage}`")
        if active_agent:
            icon, label = SPEAKERS[active_agent]
            st.markdown(f"**Active agent:** {icon} `{active_agent}`")
        else:
            st.markdown("**Active agent:** —")
        st.markdown(f"**Order:** `{state.get('order_id') or 'missing'}`  \n"
                    f"**Reason:** `{state.get('return_reason') or 'missing'}`")
        if state.get("resolution"):
            st.markdown(f"**Resolution requested:** `{state['resolution']}`")
        if state.get("guardrail_note"):
            note = state["guardrail_note"]
            (st.success if note.startswith("Approved") else st.error)(f"🛡️ Guardrail: {note}")

    with st.container(border=True):
        st.markdown("**Last turn: execution trace**")
        trace = st.session_state.traces.get(thread_id)
        if not trace:
            st.caption("Send a message to see which nodes ran and who decided each transition.")
        for step in trace or []:
            kind_icon = KIND_ICON.get(step["kind"], "⚙️")
            arrow = "🔀 handoff" if step["via"] == "agent" else "➡️ code"
            line = f"{arrow} → {kind_icon} **{step['node']}**"
            if step.get("detail"):
                line += f"  \n<small>{step['detail']}</small>"
            st.markdown(line, unsafe_allow_html=True)

# ---------------- Chat ----------------
with col_chat:
    st.subheader("💬 Support Chat")

    if not messages:
        with st.chat_message("assistant", avatar="⚙️"):
            st.markdown("Welcome! Send your 6-digit order ID and tell me why you're returning the item.")

    for msg in messages:
        if isinstance(msg, HumanMessage):
            with st.chat_message("user"):
                st.markdown(text_of(msg))
        elif isinstance(msg, ToolMessage) and msg.name in HANDOFF_TOOLS:
            st.caption(f"🔀 `{msg.name}` → {text_of(msg)}")
        elif isinstance(msg, AIMessage) and text_of(msg).strip():
            icon, label = SPEAKERS.get(msg.name, ("🤖", msg.name or "assistant"))
            with st.chat_message("assistant", avatar=icon):
                st.caption(label)
                st.markdown(text_of(msg))

    def run_turn(user_text: str):
        with st.chat_message("user"):
            st.markdown(user_text)

        trace = []
        next_via = "code"   # how the NEXT node was reached
        with st.status("Running graph…", expanded=True) as status:
            for node, update in stream(user_text, thread_id):
                detail = ""
                new_msgs = update.get("messages", [])
                handoff = next((m for m in new_msgs
                                if isinstance(m, ToolMessage) and m.name in HANDOFF_TOOLS), None)
                if node == "reason_classifier":
                    detail = (f"LLM classified reason → `{update['return_reason']}`"
                              if update.get("return_reason") else "skipped / no reason found")
                elif node == "intake_validator":
                    detail = (f"order={update.get('order_id', state.get('order_id'))}, "
                              f"reason={update.get('return_reason', state.get('return_reason'))}")
                elif node == "policy_guardrail":
                    detail = update.get("guardrail_note", "")
                elif node in AGENT_NODES and handoff is not None:
                    detail = f"called `{handoff.name}`"
                trace.append({"node": node, "kind": NODE_KIND.get(node, "deterministic"),
                              "via": next_via, "detail": detail})
                icon = KIND_ICON.get(NODE_KIND.get(node), "⚙️")
                st.write(f"{icon} {node}" + (f": {detail}" if detail else ""))
                next_via = "agent" if handoff is not None else "code"
            status.update(label="Turn complete", state="complete", expanded=False)

        st.session_state.traces[thread_id] = trace
        st.rerun()

    placeholder = {
        "collecting_info": "E.g., I want to return order 123456, it arrived damaged",
        "with_agents": "Reply to the agent…",
        "resolved": "Resolved. Press Reset in the sidebar to start over.",
    }.get(flow_stage, "")
    if prompt := st.chat_input(placeholder, disabled=(flow_stage == "resolved")):
        run_turn(prompt)
