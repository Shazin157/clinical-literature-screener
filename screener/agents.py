import re
from datetime import date
from typing import Literal

from pydantic import BaseModel, Field
from .core import (CARDIOVASCULAR_EVENTS, CARDIOVASCULAR_TERMS, DEFAULT, SGLT2_MEMBERS, Failure, Record,
                   Scope, concept_words, is_sglt2_class, is_type2_diabetes, nontrial_publication)
from .providers import InvalidModelOutput


class Fact(BaseModel):
    state: Literal["pass","fail","unknown"]
    quote: str = ""
    reason: str


class Extraction(BaseModel):
    human: Fact
    randomized: Fact
    population: Fact
    treatment: Fact
    outcome: Fact
    total: int | None
    total_quote: str


class LocatedFact(BaseModel):
    state: Literal["pass","fail","unknown"]
    sentence_id: int = Field(ge=0)
    reason: str


class LocatedExtraction(BaseModel):
    human: LocatedFact
    randomized: LocatedFact
    population: LocatedFact
    treatment: LocatedFact
    outcome: LocatedFact
    total: int | None
    total_sentence_id: int = Field(ge=0)


def indexed_passages(record):
    return dict(enumerate((s for s in re.split(r"(?<=[.!?])\s+|\n+",record.source()) if s),start=1))


def numeric_tokens(text):
    words=("one","two","three","four","five","six","seven","eight","nine","ten")
    text=re.sub(r"(?<=\d),(?=\d{3}\b)","",text.lower())
    for value,word in enumerate(words,start=1):
        text=re.sub(r"\b"+word+r"\b",str(value),text)
    return set(re.findall(r"\b\d+(?:\.\d+)?\b",text))


class Decision(BaseModel):
    record: Record
    verdict: str
    facts: dict[str, Fact]
    total: int | None


class Claim(BaseModel):
    record_id: str
    statement: str = Field(min_length=3,max_length=650)
    quotes: list[str] = Field(min_length=1,max_length=20)


class Summary(BaseModel):
    claims: list[Claim] = Field(max_length=40)
    overall: str | None = Field(default=None, min_length=3, max_length=750)

    @property
    def record_ids(self):
        return list(dict.fromkeys(claim.record_id for claim in self.claims))


class IndexedClaim(BaseModel):
    record_id: str
    statement: str = Field(min_length=3,max_length=650)
    sentence_ids: list[int] = Field(min_length=1,max_length=20)


class IndexedSummary(BaseModel):
    claims: list[IndexedClaim] = Field(max_length=40)
    overall: str | None = Field(default=None, min_length=3, max_length=750)


class OverallSynthesis(BaseModel):
    statement: str = Field(min_length=3,max_length=750)


class Issue(BaseModel):
    target: Literal["eligibility","summary"]
    record_id: str
    reason: str = Field(min_length=4,max_length=300)


class CriticFinding(Issue):
    claim_excerpt: str = Field(max_length=300)
    source_excerpt: str = Field(min_length=3,max_length=500)


class Critique(BaseModel):
    issues: list[CriticFinding] = Field(max_length=15)


def fact(state, quote, reason):
    return Fact(state=state,quote=quote,reason=reason)


def passage(text, pattern):
    for sentence in re.split(r"(?<=[.!?])\s+|\n+",text):
        if re.search(pattern,sentence,re.I):
            return sentence.strip()
    return ""


ASSIGNMENT = re.compile(r"\b(?:randomly (?:assigned|allocated)|randomi[sz]ed)\b", re.I)
PREVENTIVE_ASPIRIN = re.compile(r"aspirin(?: \(low[- ]dose, for prevention\))?|low[- ]dose aspirin for primary prevention", re.I)


def treatment_term(scope):
    return r"(?<!\w)"+re.escape(scope.treatment.split("(",1)[0].strip())+r"(?!\w)"


def treatment_cited(quote, passages, scope):
    if re.search(treatment_term(scope),quote,re.I):
        return True
    if is_sglt2_class(scope.treatment):
        terms=("|".join(map(re.escape,SGLT2_MEMBERS))+
               r"|sglt[- ]?2|sodium[- ]glucose cotransporter[- ]?2")
        return bool(re.search(r"\b(?:"+terms+r")\b",quote,re.I))
    if scope==DEFAULT:
        return False
    def words(text):
        text=re.sub(r"\bcomputed tomograph(?:y|ic)\b","CT",text,flags=re.I)
        text=re.sub(r"\bLDCT\b","low dose CT",text,flags=re.I)
        return set(concept_words(text))
    treatment=words(scope.treatment)
    cited=words(quote)
    return bool(treatment) and (treatment<=cited or (
        len(treatment & cited)>=2 and any(treatment<=words(text) for text in passages.values())
    ))


def background_treatment(record, scope):
    term=re.compile(treatment_term(scope),re.I)
    if term.search(record.title):
        return ""
    background=passage(record.abstract,r"\b(?:added to|on background treatment with)\s+"+term.pattern)
    assigned=passage(record.abstract,r"\brandomly assigned (?:treatments|therapies) were\b")
    if background and assigned and not term.search(assigned):
        return background
    for sentence in indexed_passages(record).values():
        if assignment:=ASSIGNMENT.search(sentence):
            before,arms=sentence[:assignment.start()],sentence[assignment.end():]
            if (term.search(before) and "treated with" in before.lower() and not term.search(arms)
                    and re.search(r"\bor\b",arms,re.I)):
                return sentence
    return ""


def explicit_rules(r, scope):
    """High-confidence rules only; unresolved semantic checks go to the extractor."""
    a=r.abstract
    facts={}
    n=None
    def test(key, pattern, state, reason, source=a):
        excerpt=passage(source,pattern)
        if excerpt:
            facts[key]=fact(state,excerpt,reason)
    if r.year and r.year>date.today().year:
        facts["year"]=fact("fail",str(r.year),"Publication year is after the search date.")
    elif r.year:
        facts["year"]=fact("pass" if r.year>=2015 else "fail",str(r.year),f"Publication year {r.year}.")
    else:
        facts["year"]=fact("unknown","","Publication year missing.")
    test("human",r"\b(adults?|patients?|participants?)\b","pass","Human participants described.")
    test("human",r"no human participants|\b(mice|rats)\b","fail","Nonhuman study population.")
    test("randomized",r"(?:were|was) randomi[sz]ed (?:equally |to |2:1)|randomi[sz]ed.{0,35}(?:trial enrolled|trial compared|trial, \d+ adults)","pass","Random assignment described.")
    test("randomized",r"(?:not|non[- ]?) randomi[sz]ed|retrospective cohort|prospective cohort study|retrospective registry study","fail","Nonrandomised comparison.")
    if nontrial_publication(r):
        facts["randomized"]=fact("fail",r.types,"Publication type is outside eligible randomised trials.")
    elif re.search(r"systematic review|network meta-analysis|narrative review",r.title,re.I):
        facts["randomized"]=fact("fail",r.title,"Secondary research.")
    if (r.origin=="Public" and re.search(r"\bpost[- ]trial (?:monitoring|follow[- ]up)\b",r.title,re.I)
            and (excerpt:=passage(a,r"\b(?:an? )?extended follow[- ]up\b.*\b(?:linking|linked)\b"))):
        facts["randomized"]=fact("fail",excerpt,"This publication reports post-trial record-linkage follow-up of an earlier randomised trial. The demonstration requires a randomised trial report.")
    if re.search(r"statistical analysis plan|trial protocol",r.title,re.I):
        facts["outcome"]=fact("fail",r.title,"Planned analyses rather than reported outcomes.")
    if re.search(r"\b(?:is|are) (?:also )?assessing whether\b",a,re.I) and not outcome_result_strength(r,scope):
        test("outcome",r"\bthis (?:paper|article|report) (?:describes|reports|presents) the "
             r"(?:design|methods) and baseline characteristics\b","fail",
             "This article reports methods and baseline characteristics. It does not report the trial outcome.")
    if scope==DEFAULT:
        test("population",r"adults.{0,55}type (?:2|II) diabetes","pass","Adults with type 2 diabetes.")
        test("treatment",r"(?:randomi[sz]ed (?:equally )?to|compared) metformin (?:\(.{1,25}\) )?(?:or|with|versus)","pass","Metformin evaluated against a comparator.")
        if (r.origin=="Synthetic" and re.search(r"randomized placebo-controlled trial enrolled \d+ adults",a,re.I)
                and (comparison:=passage(a,r"\bevents occurred with metformin and .{1,12} with placebo\b"))):
            facts["treatment"]=fact("pass",comparison,"Metformin and placebo comparison reported in the randomised trial.")
        test("outcome",r"(?:primary (?:outcome|endpoint)|composite outcome).*(stroke|cardiovascular death|myocardial infarction)","pass","Clinical cardiovascular endpoint reported.")
    assignment=passage(a,r"\brandomly assigned adults\b.{0,220}\b(?:receive|to)\b")
    if assignment:
        facts.setdefault("randomized",fact("pass",assignment,"Random assignment described."))
        if is_type2_diabetes(scope.population) and re.search(r"\bdiabetes\b",assignment,re.I) and not is_type2_diabetes(a):
            facts["population"]=fact("unknown",assignment,"The abstract describes adults with diabetes but does not specify the type or report type 2–specific outcomes.")
        if (PREVENTIVE_ASPIRIN.fullmatch(scope.treatment.strip())
                and re.search(r"\baspirin\b.{0,45}\b(?:75|81|100) mg\b.{0,35}\bor\b.{0,20}\bplacebo\b",assignment,re.I)
                and re.search(r"no evident cardiovascular disease",assignment,re.I)):
            facts["treatment"]=fact("pass",assignment,"Low-dose aspirin compared with placebo for primary prevention.")
    if (PREVENTIVE_ASPIRIN.fullmatch(scope.treatment.strip()) and is_type2_diabetes(scope.population)
            and not re.search(r"\b(?:diabetes|primary prevention)\b",a,re.I)):
        test("population",r"\b(?:benefit[- ]risk profile|benefits and risks) of [\w-]+ in patients with "
             r"(?:nonvalvular )?atrial fibrillation.{0,80}venous thromboembolism\b","fail",
             "The analysis addresses atrial fibrillation or venous thromboembolism outside the requested population.")
    if "outcome" not in facts and re.search(CARDIOVASCULAR_EVENTS,scope.outcome,re.I):
        test("outcome",r"\b(?:primary (?:efficacy )?(?:outcome|end\s?point)|composite outcome)\b.*\b"
             r"(?:myocardial infarction|stroke|cardiovascular death|(?:serious )?vascular events?|mace)\b",
             "pass","Clinical cardiovascular outcome includes a matching event or composite.")
    if quote:=background_treatment(r,scope):
        facts["treatment"]=fact("fail",quote,"The named treatment was background care. The randomised arms evaluated other treatments.")
    total=re.search(r"(?:enrolled|included) (?:exactly )?(\d[\d,]*) (?:adults|patients|participants|mice)|"
                    r"\b(\d[\d,]*) adults.{0,35}were randomi[sz]ed|"
                    r"\b(?:is|was) a randomi[sz]ed trial among (\d[\d,]*)|"
                    r"\b(?:a )?total of (\d[\d,]*) participants underwent randomi[sz]ation",a,re.I)
    if total:
        n=int(next(value for value in total.groups() if value).replace(",",""))
        facts["total"]=fact("pass" if n>50 else "fail",total[0],f"Reported total {n}.")
    if re.search(r"does not state how many participants were randomi[sz]ed",a,re.I):
        facts["total"]=fact("unknown",passage(a,"does not state how many"),"Total sample size unreported.")
    return facts,n


CHECKS=("human","randomized","population","treatment","outcome","total","year")
EXTRACT = ("Extract criteria for the specified comparison only. Human, random assignment, adult population, "
           "evaluated treatment and reported endpoint must match the supplied scope. A definite mismatch is fail; "
           "missing details are unknown. Return the explicitly reported total trial sample or null. Never add arms. "
           "An explicitly reported number in 'randomized trial among N participants' is the total. "
           "A drug named in an assigned arm qualifies for its drug class. Unknown age is not proof of a population mismatch. "
           "A narrower subgroup qualifies if it meets the requested population. For example, long-term smokers aged "
           "50–69 are adults with a smoking history. Match equivalent wording and abbreviations defined in the source. "
           "For a type 2 diabetes question, generic diabetes is unknown. A mixed cohort qualifies only for a matching "
           "subgroup if relevant outcomes are separately reported. "
           "Cite an endpoint measured or reported in this study. An independently reported secondary endpoint or "
           "separately reported component of a composite may match. Individual events such as myocardial infarction or stroke "
           "and relevant cardiovascular composites match a broad cardiovascular events scope. Judge each criterion independently. "
           "Claims in the introduction about what an intervention can improve do not establish "
           "that this study measured it. A nonsignificant result still qualifies. "
           "The treatment must differ between comparison arms. Background therapy and subgroup labels alone do not qualify. "
           "Newly diagnosed adults can match type 2 diabetes. The primary trial report may evaluate outcomes by original assignment. "
           "A standalone post-trial observational follow-up report is outside the demonstration's randomised-trial scope. "
           "For every pass/fail and known total, copy an exact substring of a source field as evidence. "
           "Use an empty quote only for absent details. Cite the abstract, rather than the title or index metadata, "
           "for an eligibility judgement. Index tags alone do not prove randomisation.")


def screen(r: Record, scope: Scope, model, feedback=""):
    facts,n=explicit_rules(r,scope)
    missing=[k for k in CHECKS if k not in facts]
    invalid=[]
    if not any(v.state=="fail" for v in facts.values()) and (missing or feedback):
        keys=[k for k in CHECKS if k!="year" and (k not in {"human","total"} or k not in facts)] if feedback and r.origin!="Synthetic" else missing
    else:
        keys=[]
    if keys:
        if "treatment" in keys and background_treatment(r,scope):
            keys.remove("treatment")
        for attempt in range(2):
            passages=indexed_passages(r)
            try:
                located=model.ask("Eligibility",EXTRACT+" Use the 1-based sentence IDs from the provided source. Return 0 for missing evidence.",{"scope":scope.model_dump(),"source":passages,
                                      "correction":feedback if not attempt else "Correct unsupported source references and totals. "+feedback},LocatedExtraction)
            except InvalidModelOutput:
                invalid=keys
                break
            fields={}
            for key in ("human","randomized","population","treatment","outcome"):
                item=getattr(located,key)
                fields[key]=fact(item.state,passages.get(item.sentence_id,""),item.reason)
            extraction=Extraction(**fields,total=located.total,total_quote=passages.get(located.total_sentence_id,""))
            changes={}
            invalid=[]
            for key in keys:
                if key=="total":
                    if extraction.total is None:
                        changes[key]=fact("unknown","","Total sample size unreported.")
                    else:
                        quote=extraction.total_quote
                        if (not quote or quote not in r.abstract or extraction.total<=0 or
                            not re.search(r"(?<!\d)"+str(extraction.total)+r"(?!\d)",quote.replace(",",""))):
                            invalid.append(key)
                        else:
                            changes[key]=fact("pass" if extraction.total>50 else "fail",quote,
                                              f"Reported total {extraction.total}.")
                else:
                    f=getattr(extraction,key)
                    if key=="treatment" and f.state=="pass" and not treatment_cited(f.quote,passages,scope):
                        invalid.append(key)
                    elif key=="outcome" and f.state=="pass" and re.search(
                            r"\b(?:can|could|may|might) (?:reduce|decrease|improve|increase|affect|prevent)\b",f.quote,re.I
                    ) and not numeric_tokens(f.quote):
                        invalid.append(key)
                    elif (f.state!="unknown" and not f.quote.strip()) or (f.quote and f.quote not in r.abstract):
                        invalid.append(key)
                    else:
                        changes[key]=f
            if not invalid or attempt==1:
                facts.update({key:value for key,value in changes.items() if key not in invalid})
                if "total" in changes and "total" not in invalid:
                    n=None if changes["total"].state=="unknown" else extraction.total
                break
            feedback="Provide supporting sentence IDs for "+", ".join(invalid)+"."
    for key in CHECKS:
        reason=("Screening verification was incomplete for this criterion." if key in invalid else
                "Criterion was not assessed after a definite exclusion.")
        facts.setdefault(key,fact("unknown","",reason))
    states={f.state for f in facts.values()}
    verdict=("Exclude" if "fail" in states else
             "Screening incomplete" if invalid else
             "Needs review" if "unknown" in states else "Include")
    return Decision(record=r,total=n,facts=facts,verdict=verdict)


def summarize_overall(summary, question, model, correction=""):
    return model.ask(
        "Overall summarizer",
        "Write a short plain-language takeaway comparing the findings from every supplied included study. "
        "Explain whether findings agree, and mention any differences in outcomes or follow-up that affect comparison. "
        "Use only the quoted evidence. Describe qualitative differences without numerical effect estimates, "
        "pooled results, clinical recommendations, study IDs, or a heading. Return the paragraph as statement.",
        {"question":question,"findings":[claim.model_dump() for claim in summary.claims],"revision":correction},
        OverallSynthesis,
    ).statement


def summarize(rows, question, model, correction="", scope=None):
    included=[d.record for d in rows if d.verdict=="Include"]
    if not included:
        return Summary(claims=[])
    if scope==DEFAULT and not correction and (verified:=assessment_summary(rows)):
        return verified
    instructions=("Write short plain-language findings for every included study. State actual arm counts and denominators "
                  "when reported, the assigned intervention and comparator, endpoint, follow-up and uncertainty. "
                  "Describe the current study's results only. Lead with the overall effect when reported. "
                  "Copy the reported estimate, unit and uncertainty exactly. Do not calculate percentages from ratios. "
                  "Keep composite endpoints separate from their components. Attribute every effect estimate to the exact endpoint described in the source. "
                  "Keep unlike outcomes separate. Do not infer an unreported statistic or proven benefit. "
                  "Use one or two short, complete sentences per study. Prioritize the comparison and main outcome. "
                  "Finish each statement with sentence punctuation. Include exact source quotes "
                  "that cover each number, including denominators. Spell out numbers if spelled out in source. "
                  "Put the record identifier only in record_id. Preserve differing directions across studies.")
    passages = {r.id: list(indexed_passages(r).values()) for r in included}
    evidence = {rid: dict(enumerate(sentences, start=1)) for rid,sentences in passages.items()}
    result=model.ask("Summarizer", instructions+
                     " Cite numbered source sentences using integer indices (starting at 1). "
                     "Select all sentences needed for arm denominators, outcomes, follow-up and uncertainty. "
                     "When two or more studies are provided, also fill overall with a short qualitative takeaway "
                     "that answers the research question across all of them. Describe agreement or conflicting findings "
                     "and any differences in endpoints, follow-up or populations that affect comparison. "
                     "Use plain language. Do not calculate pooled results, reuse individual effect estimates, "
                     "or claim a clinical recommendation. Leave citations and study IDs out of the overall text "
                     "because the report will link each included study. With one study, set overall to null.",
                     {"question":question,"passages":evidence,"revision":correction},IndexedSummary)
    claims=[]
    for item in result.claims:
        sentences=passages.get(item.record_id,[])
        quotes=[sentences[i-1] if 1<=i<=len(sentences) else "" for i in item.sentence_ids]
        if all(quotes):
            missing=numeric_tokens(item.statement)-numeric_tokens(" ".join(quotes))
            for sentence in sentences:
                if len(quotes)==20 or not missing:
                    break
                if numbers:=missing.intersection(numeric_tokens(sentence)):
                    quotes.append(sentence)
                    missing-=numbers
        claims.append(Claim(record_id=item.record_id,statement=item.statement,quotes=quotes))
    summary=Summary(claims=claims,overall=result.overall if len(included)>1 else None)
    if not summary.overall and len(included)>1 and set(summary.record_ids)==set(passages):
        summary.overall=summarize_overall(summary,question,model,correction)
    return summary



HEART_FAILURE_ADMISSION = r"(?:hospitali[sz]ations? for heart failure|heart failure hospitali[sz]ations?)"
CARDIOVASCULAR_DEATH = r"(?:cardiovascular death|death from cardiovascular causes)"
ENDPOINT_JOIN = r"\s*(?:or|and|/)\s*"
HEART_FAILURE_COMPOSITE = (rf"(?:{CARDIOVASCULAR_DEATH}{ENDPOINT_JOIN}{HEART_FAILURE_ADMISSION}|"
                           rf"{HEART_FAILURE_ADMISSION}{ENDPOINT_JOIN}{CARDIOVASCULAR_DEATH})")
HAZARD_RATIO = r"\b(?:hazard ratio|HR)\s*(?:of\s+|[:,=]\s*)?(\d+(?:\.\d+)?)"


def outcome_result_strength(record, scope):
    """Look for comparative results in the abstract to guide retrieval."""
    outcome = scope.outcome.split("(",1)[0].strip()
    if re.search(CARDIOVASCULAR_EVENTS,outcome,re.I):
        endpoints = (*CARDIOVASCULAR_TERMS, "serious vascular event", "cardiovascular mortality")
        endpoint = "|".join(re.escape(term.rstrip("s"))+r"s?\b" for term in endpoints)
    elif re.search(HEART_FAILURE_ADMISSION,outcome,re.I):
        endpoint = HEART_FAILURE_ADMISSION
    else:
        endpoint = re.escape(outcome)
    refers_to_endpoint = r"\b(?:the (?:primary |composite )?(?:outcome|endpoint)|(?:these |such )?events)\s+(?:occurred|were|did|was)\b"
    comparative = (r"\b(?:lower|higher|fewer|more|similar|reduced|increased|differ(?:ed|ence)?|"
                   r"occurred|observed|reported)\b")
    arms = (r"\b(?:versus|vs|compared (?:with|to)|between (?:the )?(?:two )?(?:arms|groups)|both (?:arms|groups))\b|"
            r"\d+(?:\.\d+)?\s*%[^.;]{0,90}\band\s+\d+(?:\.\d+)?\s*%")
    estimate = (r"\b(?:(?:hazard|risk|rate|odds) ratio|relative risk|(?:mean|risk) difference|HR|RR|OR)\s*"
                r"(?:of\s+|[=:,]\s*)?\d")
    strength = 0
    previous_endpoint = False
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", record.abstract):
        names_endpoint = bool(re.search(endpoint,sentence,re.I))
        relevant = names_endpoint or (previous_endpoint and re.search(refers_to_endpoint,sentence,re.I))
        previous_endpoint = names_endpoint
        if not relevant or re.search(r"\b(?:will|hypothesi[sz]ed|powered to|anticipated|expected|target sample)\b",sentence,re.I):
            continue
        if re.search(estimate,sentence,re.I):
            return 2
        if re.search(comparative,sentence,re.I) and (
                re.search(arms,sentence,re.I) or re.search(r"\b\d[\d,]*\s+(?:of \d+ )?participants?.*\band\s+\d",sentence,re.I)):
            if re.search(r"\d+(?:\.\d+)?\s*%",sentence) or len(numeric_tokens(sentence))>=2:
                return 2
            strength = 1
    return strength


def assessment_summary(rows):
    """Build a summary when the synthetic abstracts explicitly support both arms and the endpoint."""
    rows=[row for row in rows if row.verdict=="Include"]
    if not rows or any(row.record.origin!="Synthetic" for row in rows):
        return None
    words=("zero","one","two","three","four","five","six","seven","eight","nine","ten")
    number=r"(?:\d[\d,]*|"+"|".join(words)+r")"
    comparison=re.compile(
        rf"(?:the composite outcome occurred in |events occurred in )?(?P<metformin>{number})"
        rf"(?: of (?P<metformin_n>\d+))?(?: participants| events occurred)? (?:receiving|assigned|with) metformin"
        rf" and (?P<placebo>{number})(?: of (?P<placebo_n>\d+))?(?: participants)?"
        r" (?:receiving|assigned|with) placebo\.?",
        re.I,
    )
    directions=[]
    claims=[]
    all_missing_uncertainty=True
    for row in rows:
        parts=re.split(r"(?<=[.!?])\s+|\n+",row.record.abstract)
        outcome=row.facts.get("outcome")
        if not outcome or outcome.state!="pass" or not row.total:
            return None
        result=next((match for previous,sentence in zip(parts,parts[1:])
                     if previous==outcome.quote and (match:=comparison.fullmatch(sentence))),None)
        if result is None:
            return None
        metformin,placebo=(words.index(value) if value in words else int(value.replace(",",""))
                          for value in (result["metformin"].casefold(),result["placebo"].casefold()))
        arm_quote=passage(row.record.abstract,r"randomi[sz]ed to metformin \(\d+ participants\) or placebo \(\d+ participants\)")
        if arm_quote:
            metformin_n,placebo_n=map(int,re.search(r"metformin \((\d+) participants\) or placebo \((\d+) participants\)",arm_quote,re.I).groups())
        elif result["metformin_n"] and result["placebo_n"]:
            metformin_n,placebo_n=int(result["metformin_n"]),int(result["placebo_n"])
        else:
            arm_quote=passage(row.record.abstract,r"\b\d+ randomi[sz]ed to each arm\b")
            if not arm_quote:
                return None
            metformin_n=placebo_n=int(re.search(r"(\d+) randomi[sz]ed to each arm",arm_quote,re.I)[1])
        if (not 0<=metformin<=metformin_n or not 0<=placebo<=placebo_n
                or min(metformin_n,placebo_n)<=0 or metformin_n+placebo_n!=row.total
                or (result["metformin_n"] and int(result["metformin_n"])!=metformin_n)
                or (result["placebo_n"] and int(result["placebo_n"])!=placebo_n)):
            return None
        absence=passage(row.record.abstract,r"\bno confidence interval or p value\b")
        all_missing_uncertainty=all_missing_uncertainty and bool(absence)
        claims.append(Claim(record_id=row.record.id,
                            statement=f"{outcome.quote} The study reported {metformin} of {metformin_n} in the metformin group versus {placebo} of {placebo_n} in the placebo group.",
                            quotes=[quote for quote in (outcome.quote,result[0],arm_quote,absence) if quote]))
        directions.append("fewer" if metformin<placebo else "more" if metformin>placebo else "the same number of")
    if len(set(directions))==1:
        subject="The included fictional trial" if len(rows)==1 else "The included fictional trials"
        if directions[0]=="the same number of":
            overall=f"{subject} reported the same number of events in both groups."
        else:
            overall=f"{subject} reported {directions[0]} events with metformin than with placebo."
    else:
        findings=[f"{count} {'trial' if count==1 else 'trials'} reported {direction} events"
                  for direction in ("fewer","more","the same number of") if (count:=directions.count(direction))]
        overall=("The fictional trials reported mixed cardiovascular findings. Compared with placebo, "
                 +", ".join(findings[:-1])+" and "+findings[-1]+" with metformin. The reported counts are study-specific.")
    if all_missing_uncertainty:
        overall+=" The abstracts report no confidence intervals or p-values."
    return Summary(claims=claims,overall=overall)


def conflates_heart_failure_endpoint(statement, source):
    if not re.search(HEART_FAILURE_ADMISSION,statement,re.I) or re.search(
            HEART_FAILURE_COMPOSITE,statement,re.I):
        return False
    composites=re.findall(HEART_FAILURE_COMPOSITE+r"\s*\([^)]{0,220}?"+HAZARD_RATIO,source,re.I)
    return bool(set(composites) & set(re.findall(HAZARD_RATIO,statement,re.I)))


def validate_summary(rows, summary):
    allowed={r.record.id:r.record for r in rows if r.verdict=="Include"}
    issues=[]
    for c in summary.claims:
        r=allowed.get(c.record_id)
        if not r or any(not q.strip() or q not in r.source() for q in c.quotes):
            issues.append(Issue(target="summary",record_id=c.record_id,reason="Citation missing, ineligible or not verbatim."))
            continue
        # Check count tokens against cited material, including equivalent written numerals.
        if numeric_tokens(c.statement)-numeric_tokens(" ".join(c.quotes)):
            issues.append(Issue(target="summary",record_id=r.id,reason="A numeric claim lacks a supporting quoted value."))
        if conflates_heart_failure_endpoint(c.statement,r.source()):
            issues.append(Issue(target="summary",record_id=r.id,
                                reason="Use the component-specific hazard ratio for heart failure hospitalisation, "
                                       "or name the full composite endpoint when reporting its hazard ratio."))
        if not c.statement.rstrip().endswith((".","!","?")):
            issues.append(Issue(target="summary",record_id=r.id,reason="End the finding with a complete sentence."))
    for rid in set(allowed)-{c.record_id for c in summary.claims}:
        issues.append(Issue(target="summary",record_id=rid,reason="Included study is missing."))
    return issues


def supported_absence(finding):
    claim=finding.claim_excerpt.strip()
    source=finding.source_excerpt
    metrics=(r"(?:confidence intervals?|CIs?)",r"p[- ]?values?")
    absent=r"\b(?:no|without)\s+(?:(?:reported|a|any)\s+)?{metrics}\b"
    paired=rf"(?:{metrics[0]}\s+or\s+{metrics[1]}|{metrics[1]}\s+or\s+{metrics[0]})"
    for pattern in (paired,*metrics):
        expression=absent.format(metrics=pattern)
        if (re.match(r"^(?:The abstract (?:reports|provides) )?"+expression,claim,re.I)
                and re.search(expression,source,re.I) and not re.search(r"\d",claim)):
            if pattern!=paired and all(re.search(r"\b"+metric+r"\b",claim,re.I) for metric in metrics):
                continue
            return True
    return False


def objects_to_matching_subgroup(finding, scope):
    # A stated comorbidity or risk factor alone does not make a group of
    # patients with type 2 diabetes ineligible for a broad type 2 diabetes scope.
    return (
        finding.target=="eligibility"
        and re.fullmatch(r"adults with type 2 diabetes",scope.population.strip(),re.I)
        and re.search(r"\b(?:type 2 diabetes|T2DM)\b",finding.source_excerpt,re.I)
        and re.search(r"\b(?:narrower than|exceeds)\b",finding.reason,re.I)
        and re.search(r"\b(?:risk|comorbidit\w*)\b",finding.reason,re.I)
        and not re.search(r"\b(?:child\w*|pa?ediatric|adolescen\w*|age|missing|unclear|unreported|"
                          r"outcome|intervention|non.randomi[sz]ed|prediabetes|without diabetes)\b",
                          finding.reason,re.I)
    )


def critique(rows, summary, model, question, scope):
    issues=validate_summary(rows,summary)
    if issues or not summary.claims:
        return issues
    if scope==DEFAULT and summary==assessment_summary(rows):
        return []
    overall=summary.overall
    if len(summary.record_ids)>1 and not overall:
        return [Issue(target="summary",record_id="Overall summary",reason="Add a plain-language comparison of all included studies.")]
    if overall and set(re.findall(r"\b\d+(?:\.\d+)?\b",overall))-numeric_tokens(
            " ".join(quote for claim in summary.claims for quote in claim.quotes)):
        return [Issue(target="summary",record_id="Overall summary",reason="Remove unsupported numbers from the overall summary.")]
    payload=[{"id":d.record.id,"study":d.record.source(),"decision":d.verdict,
              "treatment_evidence":d.facts.get("treatment").quote if "treatment" in d.facts else "",
              "reasons":[f.reason for f in d.facts.values() if f.state!="pass"]} for d in rows if d.verdict=="Include"]
    findings=model.ask("Critic",
       'Compare claims with sources for wrong counts, arms, endpoints, eligibility or unsupported causal conclusions. '
       'Default response: {"issues":[]}. Add an issue only for a concrete, material discrepancy. '
       'Check the overall takeaway against every included study. Flag pooled estimates, exaggerated agreement, '
       'or conclusions that overlook a conflicting study or compare different endpoints as though they were the same. '
       'For an issue with the overall takeaway, use target summary, the supporting study ID, and an exact excerpt from the takeaway. '
       'An included study must compare assignment to the treatment in scope. A mention of the treatment as background care cannot satisfy this criterion. '
       'A narrower population still qualifies if it meets the scope. Additional risk factors or comorbidities do not make a matching population ineligible. '
       'A separately reported outcome qualifies even when it is also part of a composite. If the draft uses the composite estimate for a component, flag the summary rather than the eligibility. '
       'For a summary issue copy the exact disputed claim_excerpt and the exact source_excerpt that justifies the correction. '
       'For eligibility copy the exact source_excerpt and leave claim_excerpt empty. '
       'Write one short correction per issue, with no reasoning transcript. Reporting observed counts is descriptive. '
       'When the abstract says no p-value or confidence interval is reported, a claim reporting this absence is correct. '
       'Missing uncertainty measures do not make a study ineligible. Never request that the summary invent them. '
       'Myocardial infarction and stroke qualify as cardiovascular outcomes.',
       {"question":question,"scope":scope.model_dump(),"rule":"human randomized trial, year >= 2015, explicitly reported total > 50, matching population/treatment/outcome",
        "screening":payload,"claims":[{"record_id":c.record_id,"statement":c.statement} for c in summary.claims],
        "overall":overall},Critique).issues
    source_by_id={row.record.id:row.record.source() for row in rows}
    claims_by_id={}
    for claim in summary.claims:
        claims_by_id.setdefault(claim.record_id,[]).append(claim.statement)
    if overall:
        for statements in claims_by_id.values():
            statements.append(overall)
    return [
        Issue(target=item.target,record_id=item.record_id,reason=item.reason)
        for item in findings
        if item.source_excerpt.strip()
        and item.source_excerpt in source_by_id.get(item.record_id,"")
        and not objects_to_matching_subgroup(item,scope)
        and (item.target=="eligibility" or (item.claim_excerpt.strip() and any(
            item.claim_excerpt in text for text in claims_by_id.get(item.record_id,[])
        ) and not supported_absence(item)))
    ]
