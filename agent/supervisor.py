import json
import concurrent.futures
import math
import re
from langgraph.graph import StateGraph, START, END
from langchain_openai import ChatOpenAI
from langchain_core.messages import SystemMessage, HumanMessage, AIMessage

import config
from .state import AgentState, SubTask
from .sub_agents.coder import create_coder
from .sub_agents.debugger import create_debugger
from .sub_agents.searcher import create_searcher
from .sub_agents.tester import create_tester
from .sub_agents.spawner import create_spawned_agent


SUPERVISOR_PROMPT_TEMPLATE = """You are the supervisor agent. You coordinate specialized sub-agents to help with coding tasks.

MODE: {mode}

AVAILABLE SUB-AGENTS:
- coder: Writes, reads, and modifies code files.
- debugger: Finds and diagnoses bugs in code.
- searcher: Finds files, code patterns, and information in the project AND searches the web for documentation, APIs, and solutions.
- tester: Writes and runs tests.
- spawn: For tasks that don't fit the above roles (e.g., configuration, docs, setup, etc.)

HOW TO RESPOND:
If the user wants conversation or asks a simple question, respond with a plain message.

If the user asks for code work, output ONLY valid JSON with this exact format (no other text):
{{
  "plan": "brief description of the overall approach",
  "subtasks": [
    {{
      "agent_type": "searcher",
      "description": "Detailed task description for the agent",
      "relevant_files": []
    }}
  ]
}}

GUIDELINES:
- Break complex tasks into parallel subtasks assigned to different agents
- Make each subtask description detailed enough for the agent to work independently
- Include known file paths in relevant_files
- For multi-step work, include all subtasks in one plan
- If you're unsure about file locations, use the searcher
- For external documentation, API references, or error solutions, the searcher can search the web
- "spawn" agent can handle anything that isn't code-writing/debugging/searching/testing
- In "plan" mode, you ONLY output the JSON plan — do not execute anything
- In "build" mode, you plan AND execute as normal

Current workspace: the project directory
"""


AGENT_FACTORY = {
    "coder": lambda: create_coder(config.SUB_AGENT_MODEL, config.API_KEY, config.BASE_URL),
    "debugger": lambda: create_debugger(config.SUB_AGENT_MODEL, config.API_KEY, config.BASE_URL),
    "searcher": lambda: create_searcher(config.SUB_AGENT_MODEL, config.API_KEY, config.BASE_URL),
    "tester": lambda: create_tester(config.SUB_AGENT_MODEL, config.API_KEY, config.BASE_URL),
}


def _extract_json(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        start = 1
        end = len(lines)
        for i in range(len(lines) - 1, -1, -1):
            if lines[i].strip() == "```":
                end = i
                break
        text = "\n".join(lines[start:end])
    return text.strip()


def _extract_tool_call(text: str, user_request: str = "") -> dict | None:
    """Convert provider-specific XML tool output into a normal subtask."""
    if "<tool_call>" not in text:
        return None

    match = re.search(r"<function\s*=\s*([^>]+)>", text)
    if not match:
        return None

    agent_type = match.group(1).strip().lower()
    if agent_type not in AGENT_FACTORY and agent_type != "spawn":
        agent_type = "spawn"

    request = user_request.strip() or "Inspect the project and explain what it does."
    return {
        "agent_type": agent_type,
        "description": f"Use the {agent_type} agent to fulfill this user request and provide a clear final report: {request}",
        "status": "pending",
        "result": None,
        "relevant_files": [],
    }


def _fallback_report(subtasks: list[SubTask]) -> str:
    """Build a useful report when the final model call is unavailable."""
    sections = ["## Prisma report", ""]
    for subtask in subtasks:
        status = "completed" if subtask.get("status") == "completed" else "failed"
        result = subtask.get("result") or "No result returned."
        sections.append(f"### {subtask.get('agent_type', 'agent').title()} - {status}")
        sections.append(result)
        sections.append("")
    return "\n".join(sections).strip()


def _uses_local_model() -> bool:
    """Return whether the configured backend is a local model server."""
    model = str(config.SUPERVISOR_MODEL).lower()
    base_url = str(config.BASE_URL).lower()
    return ".gguf" in model or any(host in base_url for host in ("localhost", "127.0.0.1", "0.0.0.0"))


def build_supervisor_graph():
    temperature = config.TEMPERATURE
    if not math.isfinite(temperature) or temperature > 0.7:
        temperature = 0.2
    top_p = config.TOP_P
    if not math.isfinite(top_p) or not 0 < top_p <= 1:
        top_p = 0.9

    llm_kwargs = dict(
        model=config.SUPERVISOR_MODEL,
        api_key=config.API_KEY,
        base_url=config.BASE_URL,
        temperature=temperature,
        top_p=top_p,
        max_tokens=config.MAX_TOKENS,
    )
    if config.THINKING:
        llm_kwargs["extra_body"] = {"chat_template_kwargs": {"thinking": True}}
    llm = ChatOpenAI(**llm_kwargs)

    def analyze(state: AgentState):
        mode = state.get("mode", "build")
        prompt = SUPERVISOR_PROMPT_TEMPLATE.replace("{mode}", mode)
        response = llm.invoke([
            SystemMessage(content=prompt),
            *state["messages"],
        ])

        content = response.content.strip()

        try:
            json_str = _extract_json(content)
            plan = json.loads(json_str)

            if "plan" in plan and "subtasks" in plan:
                subtasks = [
                    SubTask(
                        agent_type=s["agent_type"],
                        description=s["description"],
                        status="pending",
                        result=None,
                        relevant_files=s.get("relevant_files", []),
                    )
                    for s in plan["subtasks"]
                ]
                return {"subtasks": subtasks}

        except (json.JSONDecodeError, KeyError, TypeError):
            pass

        user_request = ""
        for message in reversed(state.get("messages", [])):
            if getattr(message, "type", "") == "human":
                user_request = message.content
                break

        tool_subtask = _extract_tool_call(content, user_request)
        if tool_subtask:
            return {"subtasks": [tool_subtask]}

        return {"messages": [AIMessage(content=content)]}

    def execute_plan(state: AgentState):
        subtasks = state.get("subtasks", [])
        if not subtasks:
            return {}

        results = [None] * len(subtasks)

        def run_agent(i: int, subtask: SubTask):
            agent_type = subtask["agent_type"]
            description = subtask["description"]

            try:
                if agent_type in AGENT_FACTORY:
                    executor = AGENT_FACTORY[agent_type]()
                else:
                    task_for_spawn = f"Agent type '{agent_type}' requested.\n\nTask: {description}"
                    executor = create_spawned_agent(
                        config.SUB_AGENT_MODEL, config.API_KEY, config.BASE_URL, task_for_spawn
                    )

                result = executor.invoke({
                    "messages": [HumanMessage(content=description)],
                })
                ai_msgs = [m for m in result["messages"] if m.type == "ai"]
                return ai_msgs[-1].content if ai_msgs else "(no response)"
            except Exception as e:
                return f"Agent error: {e}"

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            future_map = {
                pool.submit(run_agent, i, subtask): i
                for i, subtask in enumerate(subtasks)
            }
            for future in concurrent.futures.as_completed(future_map):
                i = future_map[future]
                try:
                    subtasks[i]["result"] = future.result() or "(no output)"
                    subtasks[i]["status"] = "completed"
                except Exception as e:
                    subtasks[i]["result"] = f"Agent execution failed: {e}"
                    subtasks[i]["status"] = "failed"

        return {"subtasks": subtasks}

    def synthesize(state: AgentState):
        subtasks = state.get("subtasks", [])
        if not subtasks:
            return {}

        summary_parts = []
        for s in subtasks:
            status_mark = "✓" if s["status"] == "completed" else "✗"
            header = f"### {s['agent_type'].title()}: {s['description']} ({status_mark})"
            result_text = s.get("result", "") or ""
            summary_parts.append(f"{header}\n\n{result_text}")

        summary = "\n\n---\n\n".join(summary_parts)

        if _uses_local_model():
            return {"messages": [AIMessage(content=_fallback_report(subtasks))]}

        try:
            synthesis_response = llm.invoke([
                SystemMessage(content="You are a helpful coding assistant. Summarize the completed work clearly for the user."),
                HumanMessage(content=f"Here are results from sub-agents:\n\n{summary}\n\nGive the user a clear summary of what was done."),
            ])
            report = synthesis_response.content
        except Exception:
            report = _fallback_report(subtasks)

        return {"messages": [AIMessage(content=report)]}

    workflow = StateGraph(AgentState)

    workflow.add_node("analyze", analyze)
    workflow.add_node("execute_plan", execute_plan)
    workflow.add_node("synthesize", synthesize)

    def route_after_analyze(state: AgentState):
        if state.get("subtasks") and state.get("mode", "build") == "build":
            return "execute_plan"
        return END

    workflow.add_edge(START, "analyze")
    workflow.add_conditional_edges("analyze", route_after_analyze)
    workflow.add_edge("execute_plan", "synthesize")
    workflow.add_edge("synthesize", END)

    return workflow.compile()
