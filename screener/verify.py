"""Run actual retrieval and agents and retain their result. Email is always a separate human action."""
import argparse
import os
import uuid
from dotenv import load_dotenv
from .core import DEFAULT, ROOT, RUNTIME, Trace
from .providers import Model
from .workflow import run

def main():
    load_dotenv(ROOT/".env")
    parser=argparse.ArgumentParser()
    parser.add_argument("--source",choices=["Synthetic","Public","Both"],default="Synthetic")
    parser.add_argument("--model",default=os.getenv("OLLAMA_MODEL","qwen3:4b-instruct"))
    parser.add_argument("--provider",choices=["Ollama","Gemini","Groq"],default="Ollama")
    parser.add_argument("--limit",type=int,default=50)
    parser.add_argument("--web",action="store_true")
    args=parser.parse_args()
    run_id=uuid.uuid4().hex
    trace=Trace(run_id,args.provider,args.model)
    try:
        with trace.span("orchestrator"):
            result=run("What cardiovascular outcomes do eligible metformin trials report in adults with type 2 diabetes?",
                       DEFAULT,args.source,True,args.limit,args.web,Model(args.provider,args.model,trace),trace,
                       lambda event: print(event.message))
        folder=RUNTIME/"reports"
        folder.mkdir(exist_ok=True,parents=True)
        (folder/(run_id+".json")).write_text(result.model_dump_json(indent=2),encoding="utf8")
        (folder/(run_id+".txt")).write_text(result.plain(),encoding="utf8")
        print("Run:",run_id,"| Critic:", "cleared" if result.cleared else "blocked")
        for issue in result.problems:
            print(issue)
        if not result.cleared:
            raise SystemExit(2)
    finally:
        trace.finish()
if __name__=="__main__":
    main()

