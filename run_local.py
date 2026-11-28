import argparse
import json
import os
from pathlib import Path
from uuid import uuid4

from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from retail_mas.graph import build_graph


def main():
    parser = argparse.ArgumentParser(description="Run one synthetic retail conversation.")
    parser.add_argument("--trace", type=Path, help="Write execution records to a new JSONL file.")
    args = parser.parse_args()
    if args.trace and (args.trace.suffix != ".jsonl" or args.trace.exists()):
        parser.error("--trace must name a new .jsonl file")

    os.environ["LANGSMITH_TRACING"] = "false"
    os.environ["LANGCHAIN_TRACING_V2"] = "false"
    graph = build_graph(InMemorySaver())
    config = {"configurable": {"thread_id": str(uuid4())}, "recursion_limit": 40}
    result = graph.invoke({"messages": [HumanMessage(content=input("You: "))]}, config)

    while result.get("__interrupt__"):
        question = result["__interrupt__"][0].value["question"]
        print(f"Agent: {question}")
        reply = input("You: ").strip()
        while not reply:
            reply = input("You: ").strip()
        result = graph.invoke(Command(resume=reply), config)

    print("Agent:", result["agent_result"]["customer_message"])
    if args.trace:
        with args.trace.open("x", encoding="utf-8") as trace:
            for step in result["execution_history"]:
                trace.write(json.dumps(step, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
