import concurrent.futures
import json
import statistics
import time

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI

import config
from agent.supervisor import AGENT_FACTORY, SUPERVISOR_PROMPT_TEMPLATE, _extract_json
from agent.sub_agents.spawner import create_spawned_agent

BENCH_TASKS = [
    (
        "Repo Architecture Audit",
        "Do NOT modify any files. Break this into 4 parallel read-only subtasks: "
        "(1) searcher: find all files in agent/ and list their roles; "
        "(2) debugger: inspect agent/supervisor.py for potential error-handling edge cases; "
        "(3) tester: inspect tests/test_sub_agents.py and summarize what is covered; "
        "(4) coder: read config.py and summarize how model routing works.",
    ),
    (
        "Tools & State Review",
        "Do NOT modify any files. Break this into 3 parallel read-only subtasks: "
        "(1) coder: read agent/state.py and explain the AgentState schema; "
        "(2) debugger: inspect agent/tools.py for any security or path-handling risks; "
        "(3) tester: inspect tests/test_tools.py and list the tested functions.",
    ),
    (
        "CLI & UX Inspection",
        "Do NOT modify any files. Break this into 3 parallel read-only subtasks: "
        "(1) searcher: find all files in utils/ and summarize their purpose; "
        "(2) coder: read main.py and explain the CLI startup flow; "
        "(3) tester: inspect tests/test_cli_ux.py and summarize the assertions.",
    ),
    (
        "Sub-Agent Capabilities Check",
        "Do NOT modify any files. Break this into 4 parallel read-only subtasks: "
        "(1) coder: read agent/sub_agents/coder.py and list its tools; "
        "(2) debugger: read agent/sub_agents/debugger.py and list its tools; "
        "(3) searcher: read agent/sub_agents/searcher.py and list its tools; "
        "(4) tester: read agent/sub_agents/tester.py and list its tools.",
    ),
    (
        "Integration & Security Check",
        "Do NOT modify any files. Break this into 3 parallel read-only subtasks: "
        "(1) searcher: read SECURITY.md and summarize the security policy; "
        "(2) tester: inspect tests/test_integration.py and summarize what end-to-end flows are tested; "
        "(3) debugger: check agent/supervisor.py for thread-safety issues in execute_plan.",
    ),
]


def run_single_subtask(subtask: dict) -> tuple[bool, str]:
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
        result = executor.invoke({"messages": [HumanMessage(content=description)]})
        ai_msgs = [m for m in result["messages"] if m.type == "ai"]
        out = ai_msgs[-1].content.strip() if ai_msgs else ""
        ok = bool(out) and not out.startswith("Agent error:")
        return ok, out
    except Exception as e:
        return False, f"Agent error: {e}"


def run_plan(subtasks: list[dict], max_workers: int) -> tuple[float, int, int]:
    t0 = time.perf_counter()
    passed = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(run_single_subtask, st) for st in subtasks]
        for fut in concurrent.futures.as_completed(futures):
            ok, _ = fut.result()
            if ok:
                passed += 1
    elapsed = time.perf_counter() - t0
    return elapsed, passed, len(subtasks)


def main():
    print(f"Supervisor Model : {config.SUPERVISOR_MODEL}")
    print(f"Sub-Agent Model  : {config.SUB_AGENT_MODEL}")
    print(f"Base URL         : {config.BASE_URL}\n")

    llm = ChatOpenAI(
        model=config.SUPERVISOR_MODEL,
        api_key=config.API_KEY,
        base_url=config.BASE_URL,
        temperature=0.0,
        max_tokens=2048,
    )

    rows = []
    total_subtasks = 0
    total_par_ok = 0
    total_seq_ok = 0
    valid_plans = 0

    for name, prompt in BENCH_TASKS:
        print(f"Running task: {name} ...")
        sys_prompt = SUPERVISOR_PROMPT_TEMPLATE.replace("{mode}", "build")
        resp = llm.invoke([SystemMessage(content=sys_prompt), HumanMessage(content=prompt)])
        try:
            plan = json.loads(_extract_json(resp.content))
            subtasks = plan["subtasks"]
            valid_plans += 1
        except Exception as e:
            print(f"  [!] Plan JSON parse failed: {e}")
            continue

        seq_t, seq_ok, n = run_plan(subtasks, max_workers=1)
        par_t, par_ok, _ = run_plan(subtasks, max_workers=4)
        speedup = seq_t / par_t if par_t > 0 else 0.0

        total_subtasks += n
        total_seq_ok += seq_ok
        total_par_ok += par_ok
        rows.append((name, n, seq_t, par_t, speedup, par_ok))
        print(f"  subtasks={n} | seq={seq_t:.2f}s | par={par_t:.2f}s | speedup={speedup:.2f}x | ok={par_ok}/{n}")

    print("\n" + "=" * 86)
    print("PRISMA AGENT BENCHMARK: SEQUENTIAL (1 worker) vs. PARALLEL (4 workers)")
    print("=" * 86)
    print(f"{'Task':<30} | {'Subtasks':<8} | {'Seq (s)':<8} | {'Par (s)':<8} | {'Speedup':<8} | {'Success'}")
    print("-" * 86)
    for name, n, seq_t, par_t, speedup, par_ok in rows:
        print(f"{name:<30} | {n:<8d} | {seq_t:<8.2f} | {par_t:<8.2f} | {speedup:<7.2f}x | {par_ok}/{n}")

    if rows:
        sum_seq = sum(r[2] for r in rows)
        sum_par = sum(r[3] for r in rows)
        avg_speedup = sum_seq / sum_par if sum_par > 0 else 0.0
        med_speedup = statistics.median(r[4] for r in rows)
        print("-" * 86)
        print(f"Plan JSON Parse Rate     : {valid_plans}/{len(BENCH_TASKS)} ({valid_plans/len(BENCH_TASKS)*100:.1f}%)")
        print(f"Subtask Success (Par)    : {total_par_ok}/{total_subtasks} ({total_par_ok/total_subtasks*100:.1f}%)")
        print(f"Subtask Success (Seq)    : {total_seq_ok}/{total_subtasks} ({total_seq_ok/total_subtasks*100:.1f}%)")
        print(f"Total Wall-Clock Time    : Seq {sum_seq:.2f}s -> Par {sum_par:.2f}s ({avg_speedup:.2f}x overall | {med_speedup:.2f}x median)")


if __name__ == "__main__":
    main()
