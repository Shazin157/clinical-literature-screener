from dataclasses import dataclass
from datetime import date
import re
from xml.etree.ElementTree import ParseError
from typing import Callable

from pydantic import BaseModel, Field, ValidationError
from .agents import Decision, Summary, assessment_summary, critique, outcome_result_strength, screen, summarize
from .core import CARDIOVASCULAR_EVENTS, DEFAULT, Failure, Scope, Source, validate_question
from .email_format import EmailContent
from .providers import ModelUnavailable
from .retrieval import (europe_pmc, publication_in_window, pubmed, requested_publication_window,
                        search_dates, synthetic, web_search)


@dataclass(frozen=True)
class Progress:
    agent: str
    message: str
    completed: int = 0
    total: int = 0


def question_route(question):
    local = bool(re.search(r"\b(synthetic|fictional|local (?:dataset|abstracts?)|syn\d+)\b", question, re.I))
    public = bool(re.search(r"\b(pubmed|live search|public literature|real (?:trials|studies|evidence))\b", question, re.I))
    mode = "Both" if local == public else "Synthetic" if local else "Public"
    recent = mode != "Synthetic" and bool(re.search(r"\b(recent|latest|last five years|last 5 years)\b", question, re.I))
    return mode, recent


ASSESSMENT_WORDS = frozenset("""
    a all an and are assessment both can compare comparison data dataset did do does eligible
    evidence fake fictional find findings five for from get have how in include is last latest
    literature local metformin newest of on or outcome outcomes papers please public published
    pubmed qualify randomised randomized real recent report reported results rules screening search
    show studies study synthetic test the these those to trial trials under use was were what
    which with years
""".split())


def validate_screening_question(question, scope):
    validate_question(question)
    text = question.strip().casefold()
    is_definition = re.match(r"^(?:what (?:is|are)|define)\b",text) and not re.search(
        r"\b(?:trials?|studies|evidence|outcomes?|effects?|effectiveness|efficacy|safety|risk|compared|versus)\b",text)
    if is_definition:
        raise Failure("Enter a clinical trial question about a population, treatment, and outcome.")
    outcome=scope.outcome.strip().casefold()
    if (re.search(CARDIOVASCULAR_EVENTS,text)
            and outcome in {"mi","myocardial infarction","stroke","cardiovascular death"} and outcome not in text):
        raise Failure("The question asks about cardiovascular events. Set Outcome in Research scope to Cardiovascular events.")
    if scope==DEFAULT:
        words=set(re.findall(r"[a-z]+",text))
        assessment_request=bool(words) and words<=ASSESSMENT_WORDS
        default_topic="metformin" in words and bool(
            words & {"cardiovascular","cardiac","stroke","mace","myocardial","heart"})
        if not (assessment_request or default_topic):
            raise Failure("Open Research scope and set the population, intervention, and outcome for this question.")


def validate_scope_terms(scope):
    if any("|" in term for term in scope.model_dump().values()):
        raise Failure("Use one concept per Research scope field. Put alternatives separated by | in the PubMed search terms.")


class Report(BaseModel):
    question: str
    scope: Scope
    date: str
    provider: str
    model: str
    sources: list[Source] = Field(default_factory=list)
    rows: list[Decision] = Field(default_factory=list)
    summaries: dict[str,Summary] = Field(default_factory=dict)
    problems: list[str] = Field(default_factory=list)
    history: list[str] = Field(default_factory=list)
    public_limit: int | None = None
    public_recent: bool | None = None
    public_window: tuple[date,date] | None = None

    @property
    def public_candidates_checked(self):
        return sum(source.candidate_count for source in self.sources if source.name!="Local RAG")

    @property
    def public_budget_note(self):
        if self.public_limit is not None:
            return f"Public candidates checked: {self.public_candidates_checked} of {self.public_limit} allowed."
        return None

    @property
    def public_search_date_note(self):
        for source in self.sources:
            if source.name not in {"PubMed","Europe PMC"}:
                continue
            window = source.publication_window
            if window is None:
                # Older reports retained the exact dates in the query text.
                match = re.search(r'"(\d{4}/\d{2}/\d{2})"\[dp\] : "(\d{4}/\d{2}/\d{2})"\[dp\]|'
                                  r'FIRST_PDATE:\[(\d{4}-\d{2}-\d{2}) TO (\d{4}-\d{2}-\d{2})\]',source.note)
                if match:
                    try:
                        window = tuple(date.fromisoformat(value.replace("/","-")) for value in match.groups() if value)
                    except ValueError:
                        continue
            if window:
                start,end = window
                searched_on = source.searched_on or date.fromisoformat(self.date)
                label = "Recent (last five years)" if window==search_dates(True,searched_on) else "Publication window"
                return f"Search date {searched_on:%d %b %Y} · {label} {start:%d %b %Y} to {end:%d %b %Y}, inclusive"
        if self.public_window is not None or self.public_recent is not None:
            searched_on = date.fromisoformat(self.date)
            window = self.public_window or search_dates(self.public_recent,searched_on)
            start,end = window
            label = "recent (last five years)" if window==search_dates(True,searched_on) else "publication window"
            return f"Search attempted {searched_on:%d %b %Y} · Requested {label} {start:%d %b %Y} to {end:%d %b %Y}, inclusive"
        return f"Search date {self.date} · Publication window unavailable in this saved run"

    def evidence_table(self, origin):
        from .agents import passage
        records=[]
        for row in self.rows:
            r=row.record
            if r.origin!=origin:
                continue
            evidence=r.abstract
            result=passage(evidence,r"(?:events? (?:occurred|in|with|were reported)|composite outcome occurred|reported .{0,20}events|hazard ratio)")
            records.append({"ID":r.id,"Source":r.via,"Study":r.title,"Year":r.year,"Publication date":r.publication_label,
                            "Total":row.total,"Decision":row.verdict,
                            "Population":row.facts["population"].quote or "Unreported",
                            "Comparison":row.facts["treatment"].quote or "Unreported",
                            "Endpoint":row.facts["outcome"].quote or "Unreported",
                            "Follow-up":passage(evidence,r"\b\d+[- ](?:months?|years?|weeks?)\b") or "Unreported",
                            "Reported result":result or "See cited synthesis" if row.verdict=="Include" else "Outside synthesis",
                            "Citation":r.url})
        return records

    def exclusions(self, origin):
        return [{"ID":row.record.id,"Study":row.record.title,"Year":str(row.record.year or "Unreported"),"Failed rule":
                 " / ".join(f"{key.capitalize()} — {fact.reason}" for key,fact in row.facts.items()
                            if fact.state=="fail"),
                 "Source excerpt":" / ".join(dict.fromkeys(fact.quote for fact in row.facts.values()
                                                           if fact.state=="fail" and fact.quote)),
                 "Citation":row.record.url,"Publication date":row.record.publication_label}
                for row in self.rows if row.record.origin==origin and row.verdict=="Exclude"]

    def no_summary(self, origin):
        if not self.available(origin):
            return "Evidence from this source was unavailable."
        if any(row.record.origin==origin and row.verdict=="Screening incomplete" for row in self.rows):
            return "Screening is incomplete. Some records could not be verified."
        if any(row.record.origin==origin and row.verdict=="Include" for row in self.rows):
            return "A cited synthesis is unavailable for the included studies."
        if any(row.record.origin==origin and row.verdict=="Needs review" for row in self.rows):
            return "No retrieved study was confirmed eligible. See the records needing review for missing evidence."
        return "No retrieved record met all inclusion criteria."

    def overall_takeaway(self, origin):
        summary=self.summaries[origin]
        rows=[row for row in self.rows if row.record.origin==origin]
        included=[row for row in rows if row.verdict=="Include"]
        if rows and re.match(r'^[\s"“]*(?:which|what)\b.*\b(?:qualif(?:y|ies)|meet\b.*\bcriteria)\b',self.question,re.I):
            counts=[f"{count} {('needs review' if count==1 and verdict=='Needs review' else label)}"
                    for verdict,label in (("Include","included"),("Exclude","excluded"),
                    ("Needs review","need review"),("Screening incomplete","screening incomplete"))
                    if (count:=sum(row.verdict==verdict for row in rows))]
            eligible=[row.record.id for row in included]
            return "Screening decisions: "+", ".join(counts)+".",eligible
        if self.cleared and summary.overall:
            return summary.overall,summary.record_ids
        if origin=="Synthetic" and self.scope==DEFAULT and (verified:=assessment_summary(included)):
            return verified.overall,verified.record_ids
        if self.cleared and len(included)==1 and len(summary.claims)==1:
            claim=summary.claims[0]
            return claim.statement,[claim.record_id]
        if not included:
            return self.no_summary(origin),[]
        count=len(included)
        description="One study qualified." if count==1 else f"{count} studies qualified."
        return description+" An overall interpretation of the findings could not be verified.",[]

    @property
    def cleared(self):
        return not self.problems and all(row.verdict!="Screening incomplete" for row in self.rows)

    def plain(self, *, content: EmailContent | None=None):
        selected=content or EmailContent()
        lines=[self.question,"",f"Screened {self.date} | {self.provider} / {self.model}",
               "Scope: "+" / ".join(self.scope.model_dump().values())]
        if selected.coverage:
            sources=selected.sources(self)
            if sources or content is None:
                lines+=["","RETRIEVAL"]
                if "Public" in selected.origins and (budget_note:=self.public_budget_note):
                    lines.append(budget_note)
                lines.extend(f"{s.name} [{s.status}]: {s.note}" for s in sources)
        for origin,summary in self.summaries.items():
            if origin not in selected.origins:
                continue
            origin_rows=[row for row in self.rows if row.record.origin==origin]
            rows=[row for row in origin_rows if row.verdict in selected.decisions]
            if not selected.summary and not rows:
                continue
            lines+=["",origin.upper()+" EVIDENCE"]
            if selected.summary:
                takeaway,ids=self.overall_takeaway(origin)
                lines.extend(["Overall summary",takeaway+(f" [{', '.join(ids)}]" if ids else "")])
                if summary.claims:
                    lines.extend(["","Individual study findings",*[f"{c.statement} [{c.record_id}]" for c in summary.claims]])
            detailed=[row for row in rows if row.verdict!="Exclude"]
            table=[item for item in self.evidence_table(origin) if item["Decision"] in selected.decisions and item["Decision"]!="Exclude"]
            if table:
                columns=("ID","Study","Decision","Year","Total","Endpoint","Citation")
                lines+=["","Evidence table"," | ".join(columns)]
                lines+=[" | ".join(str(item[key]) if item[key] is not None else "Unreported" for key in columns) for item in table]
            excluded=self.exclusions(origin) if "Exclude" in selected.decisions else []
            if excluded:
                columns=("ID","Study","Year","Failed rule","Source excerpt","Citation")
                lines+=["","Excluded studies"," | ".join(columns),
                        *(" | ".join(item[column] for column in columns) for item in excluded)]
            if detailed:
                lines+=["","Screening evidence and citations"]
            for row in detailed:
                r=row.record
                lines.append(f"[{r.id}] {r.title} ({r.via}) {r.url}")
                for key,f in row.facts.items():
                    lines.append(f"  {key}: {f.state} — {f.reason}"+(f' “{f.quote}”' if f.quote else ""))
            if selected.summary and summary.claims:
                records={row.record.id:row.record for row in origin_rows}
                for c in summary.claims:
                    lines.append(f"[{c.record_id}] "+" / ".join(c.quotes))
                    if content and origin=="Public" and c.record_id in records and "Include" not in selected.decisions:
                        lines.append(f"Source: {records[c.record_id].url}")
            if "Include" in selected.decisions:
                for item in self.evidence_table(origin):
                    if item["Decision"]=="Include":
                        lines.append(f"[{item['ID']}] Follow-up: {item['Follow-up']} | Outcome: {item['Endpoint']} | Result: {item['Reported result']}")
        if self.problems:
            lines+=["","Unresolved issues",*self.problems]
        footer="Abstract-level assessment."
        if content is None or ("Synthetic" in selected.origins and "Synthetic" in self.summaries):
            footer+=" Synthetic findings are fictional."
        lines+=["",footer]
        return "\n".join(lines)

    def available(self,origin):
        return any(s.status!="unavailable" for s in self.sources
                   if (s.name=="Local RAG")== (origin=="Synthetic"))


def capture(name, operation):
    try:
        return operation()
    except (Failure,OSError,ValueError,KeyError,TypeError,ParseError) as exc:
        return Source(name=name,status="unavailable",note=str(exc) if isinstance(exc,Failure) else
                      f"Could not read or validate source ({type(exc).__name__}).")


def draft(report, model, trace, changes="", progress=lambda _:None):
    report.problems=[]
    for origin in report.summaries:
        group=[r for r in report.rows if r.record.origin==origin]
        correction=changes
        for attempt in range(2):
            action = "Revising" if attempt or changes else "Drafting"
            progress(Progress("synthesis", f"{action} the {origin.lower()} evidence summary"))
            with trace.span("summarizer",origin=origin,revision=attempt):
                summary=summarize(group,report.question,model,correction,report.scope)
            progress(Progress("critique", f"Checking citations and claims in the {origin.lower()} report"))
            with trace.span("critic",origin=origin,revision=attempt):
                issues=critique(group,summary,model,report.question,report.scope)
            report.summaries[origin]=summary
            if not issues:
                break
            correction="\n".join([changes]+[f"{i.record_id}: {i.reason}" for i in issues])
            report.history.append(f"{origin}, check {attempt+1}: {correction}")
            trace.emit("critic.verdict","revise",issue_count=len(issues))
            if attempt:
                report.problems.append(correction)
                break
            for i,row in enumerate(group):
                targeted=[x.reason for x in issues if x.target=="eligibility" and x.record_id==row.record.id]
                if targeted:
                    progress(Progress("eligibility", f"Rechecking {row.record.id} after Critic feedback"))
                    with trace.span("eligibility.revision"):
                        revised=screen(row.record,report.scope,model," ".join(targeted))
                    report.rows[report.rows.index(row)]=revised
                    group[i]=revised
    if pending := [row.record.id for row in report.rows if row.verdict=="Screening incomplete"]:
        report.problems.append("Screening could not be verified for: "+", ".join(pending)+".")
    return report


def run(question, scope, mode, recent, cap, additional_web_search, model, trace,
        progress:Callable[[Progress], None]=lambda _:None, *, query_plan=None):
    validate_screening_question(question,scope)
    validate_scope_terms(scope)
    if mode not in {"Synthetic","Public","PubMedOnly","Both","BothPubMed"} or not 1<=cap<=100:
        raise Failure("Invalid source selection or record limit.")
    searched_on=date.today()
    explicit_window=requested_publication_window(question,searched_on) if mode!="Synthetic" else None
    report=Report(question=question,scope=scope,date=searched_on.isoformat(),provider=model.provider,model=model.model)
    incomplete=[]
    model_unavailable=False

    target=min(2,cap)
    public_results=[]

    def evidence_status():
        eligible=len(public_results)
        usable=sum(strength>0 for strength in public_results)
        quantified=public_results.count(2)
        description=(f"{eligible} eligible; {usable} with a reported comparison for the outcome "
                     f"({quantified} with numbers).")
        return usable>=target and quantified>0,description

    def process(source,origin):
        nonlocal model_unavailable
        report.sources.append(source)
        trace.emit("retrieval.result",source.status,source=source.name,record_count=len(source.records),
                   candidates_checked=source.candidate_count)
        report.summaries.setdefault(origin,Summary(claims=[]))
        for idx,r in enumerate(source.records,1):
            progress(Progress("eligibility",f"Screening {r.id} from {source.name}",idx-1,len(source.records)))
            try:
                with trace.span("eligibility",record_id=r.id):
                    decision=screen(r,scope,model)
                report.rows.append(decision)
                if origin=="Public" and decision.verdict=="Include":
                    public_results.append(outcome_result_strength(r,scope))
                if decision.verdict=="Screening incomplete":
                    trace.emit("eligibility.grounding","error",record_id=r.id)
                progress(Progress("eligibility",f"Screened {r.id} from {source.name}",idx,len(source.records)))
            except Failure as exc:
                incomplete.append(f"{r.id}: screening incomplete. {exc}")
                incomplete.append(f"{source.name}: processed {idx-1} of {len(source.records)} records before the failure.")
                model_unavailable=isinstance(exc,ModelUnavailable)
                break
    if mode in {"Synthetic","Both","BothPubMed"}:
        progress(Progress("retrieval","Ranking local abstracts"))
        process(capture("Local RAG",lambda:synthetic(question,scope,trace)),"Synthetic")
    if mode!="Synthetic" and not model_unavailable:
        report.public_limit=cap
        report.public_recent=recent
        period=explicit_window or recent
        report.public_window=search_dates(period,searched_on)
        pubmed_only=mode in {"PubMedOnly","BothPubMed"}
        pubmed_limit=cap
        web_reserve=0
        if not pubmed_only:
            pubmed_limit=max(1,cap*7//10)
            web_reserve=max(1,cap//10) if cap>=3 else 0
            if web_reserve:
                pubmed_limit=min(pubmed_limit,cap-web_reserve-1)
        progress(Progress("retrieval","Searching PubMed and fetching abstracts"))
        with trace.span("retrieval.pubmed"):
            if query_plan is not None:
                trace.emit("retrieval.query_plan","applied")
            source=capture("PubMed",lambda:pubmed(scope,period,pubmed_limit,trace,query_plan))
        if pubmed_only:
            source.note+=" PubMed was the only public source selected."
        process(source,"Public")
        known=list(source.records)
        remaining=cap-report.public_candidates_checked
        enough,description=evidence_status()
        source.note+=f" Screening: {description}"
        if not pubmed_only and not model_unavailable and remaining>0 and not enough:
            europe_limit=max(1,remaining-web_reserve)
            progress(Progress("retrieval","Searching Europe PMC for additional literature"))
            with trace.span("retrieval.europe_pmc"):
                europe=capture("Europe PMC",lambda:europe_pmc(scope,period,europe_limit,trace,known,query_plan))
            europe.note=f"PubMed evidence was limited: {description} "+europe.note
            process(europe,"Public")
            known.extend(europe.records)
            enough,description=evidence_status()
            europe.note+=f" Combined literature screening: {description}"
        remaining=cap-report.public_candidates_checked
        if not pubmed_only and not model_unavailable and remaining>0 and (not enough or additional_web_search):
            progress(Progress("retrieval","Searching Tavily and checking publisher pages"))
            reason=(f"Literature evidence was limited: {description}" if not enough
                    else "Additional web search enabled.")
            with trace.span("retrieval.web"):
                web=capture("Tavily",lambda:web_search(scope,trace,known,reason,min(remaining,10)))
            if period and web.records:
                start,end=report.public_window
                before=len(web.records)
                web.records=[r for r in web.records if publication_in_window(r,start,end)]
                web.note+=f" Publication filter omitted {before-len(web.records)} out-of-window or insufficiently dated candidates."
            process(web,"Public")
    if model_unavailable:
        report.problems=[*incomplete,"Further retrieval and synthesis were skipped after the model request failed."]
        return report
    if all(s.status=="unavailable" for s in report.sources):
        report.problems=["All requested sources unavailable."]
        return report
    try:
        draft(report,model,trace,progress=progress)
    except Failure as exc:
        report.problems.append(f"Report review incomplete. {exc}")
    report.problems.extend(incomplete)
    return report
