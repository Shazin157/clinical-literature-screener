"""Replay saved, allowlisted trace metadata to the configured Opik workspace."""

import argparse
import json
import re
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

from .core import ROOT, RUNTIME, opik_client


FIELDS = ("status", "duration_ms", "attempt", "backoff_seconds", "error_type", "http_status", "tokens",
          "format_attempt", "origin", "record_id", "revision", "issue_count", "source", "record_count",
          "candidates_checked")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_ids", nargs="+")
    args = parser.parse_args()
    load_dotenv(ROOT/".env")
    for run_id in args.run_ids:
        if not re.fullmatch(r"[a-f0-9]{32}", run_id):
            parser.error("Each run ID must be a 32-character hexadecimal value.")
        if not (RUNTIME/"traces"/f"{run_id}.jsonl").is_file():
            parser.error(f"No saved trace for {run_id}.")
    client = opik_client()
    if not client:
        parser.exit(1, "Configure Opik in Settings or .env first.\n")
    queued = []
    for run_id in args.run_ids:
        path = RUNTIME/"traces"/f"{run_id}.jsonl"
        events = [json.loads(line) for line in path.read_text(encoding="utf8").splitlines() if line]
        if not events:
            continue
        timed = []
        for event in events:
            end = datetime.fromtimestamp(event["time"], timezone.utc)
            start = end - timedelta(milliseconds=event["duration_ms"])
            timed.append((start, end, event))
        trace = client.trace(name="literature_screen.replay", start_time=min(start for start, _, _ in timed),
                             end_time=max(end for _, end, _ in timed),
                             metadata={"run_id": run_id, "provider": events[0]["provider"],
                                       "model": events[0]["model"], "replayed": True})
        for start, end, event in timed:
            trace.span(name=event["stage"], start_time=start, end_time=end,
                       metadata={field: event[field] for field in FIELDS if field in event})
        queued.append((run_id,trace.id,len(events)))
        print(f"Queued {len(events)} events for run {run_id} as Opik trace {trace.id}.")
    if not client.flush(timeout=20):
        parser.exit(1, "Opik did not confirm upload. Inspect the queued trace IDs before retrying.\n")
    for run_id, trace_id, count in queued:
        try:
            remote = client.get_trace_content(trace_id)
            spans = client.search_spans(trace_id=trace_id,max_results=count,
                                        wait_for_at_least=count,wait_for_timeout=15)
        except Exception:
            parser.exit(1, f"Could not retrieve Opik trace {trace_id}. Check that it is visible before replaying.\n")
        rows = []
        for span in spans:
            metadata = span.metadata if isinstance(span.metadata,dict) else {}
            rows.append({"name":span.name,"start_time":span.start_time,"end_time":span.end_time,
                         "metadata":{field:metadata[field] for field in FIELDS if field in metadata}})
        folder = RUNTIME/"opik"
        folder.mkdir(parents=True,exist_ok=True)
        path = folder/f"{run_id}.json"
        path.write_text(json.dumps({"run_id":run_id,"opik_trace_id":remote.id,"name":remote.name,
                                    "spans":rows}, indent=2,default=str)+"\n",encoding="utf8")
        print(f"Verified {len(rows)} Opik spans. Export saved to {path}.")


if __name__ == "__main__":
    main()
