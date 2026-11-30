import argparse
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

from dotenv import load_dotenv
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from matrace.tracing.collector import TraceRecorder


def main():
    parser = argparse.ArgumentParser(description="Run one synthetic retail conversation.")
    parser.add_argument("--trace", type=Path, help="Write a local trace to a new JSONL file.")
    args = parser.parse_args()
    if args.trace and (args.trace.suffix != ".jsonl" or args.trace.exists()):
        parser.error("--trace must name a new .jsonl file")

    load_dotenv(Path(__file__).resolve().parents[1] / ".env")

    from retail_mas.graph import build_graph

    graph = build_graph(InMemorySaver())
    config = {"configurable": {"thread_id": str(uuid4())}, "recursion_limit": 40}
    with TraceRecorder(args.trace) if args.trace else nullcontext() as trace:
        if trace:
            config["metadata"] = trace.metadata
        result = graph.invoke({"messages": [HumanMessage(content=input("You: "))]}, config, context=trace)

        while result.get("__interrupt__"):
            question = result["__interrupt__"][0].value["question"]
            print(f"Agent: {question}")
            reply = input("You: ").strip()
            while not reply:
                reply = input("You: ").strip()
            result = graph.invoke(Command(resume=reply), config, context=trace)

        final = result["agent_result"]
        if trace:
            trace.finish(final, "failed" if final["status"] == "failed" else "completed")
        print("Agent:", final["customer_message"])


if __name__ == "__main__":
    main()
