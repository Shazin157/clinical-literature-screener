"""Record an operator's manual inbox check using the stored Message-ID."""
import argparse
from email import policy
from email.parser import BytesParser
from .delivery import Ledger
from .core import Trace
from .workflow import Report


def main():
    p=argparse.ArgumentParser()
    p.add_argument("run_id")
    arg=p.parse_args()
    ledger=Ledger()
    row=ledger.latest(arg.run_id)
    if not row or row["state"] not in {"in_flight","unknown","accepted_by_gmail"}:
        raise SystemExit("No unresolved or accepted send found.")
    msg=BytesParser(policy=policy.default).parsebytes(row["mime"])
    print("Inspect the test inbox. Compare the recipient, subject and complete body.")
    print("Gmail search: rfc822msgid:"+str(msg["Message-ID"]).strip("<>"))
    if input("After confirming receipt, type VERIFIED: ").strip()=="VERIFIED":
        ledger.transition(row["id"],{"in_flight","unknown","accepted_by_gmail"},"delivered_verified")
        report=Report.model_validate_json(row["report"])
        trace=Trace(row["run"],report.provider,report.model)
        with trace.span("delivery.verify"):
            trace.emit("delivery.status","delivered_verified")
        trace.finish()
        print("Recorded verified receipt.")
if __name__=="__main__":
    main()

