from concurrent.futures import ThreadPoolExecutor
import json
from datetime import date
from threading import Event
from types import SimpleNamespace
from xml.etree.ElementTree import fromstring

import pytest
import requests

from screener import core, delivery, export_traces, retrieval, settings, workflow
from screener.agents import Claim, CriticFinding, Critique, Issue, LocatedExtraction, Summary, conflates_heart_failure_endpoint, critique, explicit_rules, screen, treatment_cited, validate_summary
from screener.core import DEFAULT, Failure, Record, Source, Trace
from screener.delivery import Ledger
from screener.providers import Model
from screener.retrieval import synthetic
from screener.workflow import Report


class MockModel:
    provider = model = "mock"

    def ask(self, role, *args):
        raise AssertionError(role)


@pytest.fixture
def trace(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "RUNTIME", tmp_path)
    monkeypatch.setattr(settings, "RUNTIME", tmp_path)
    monkeypatch.delenv("OPIK_API_KEY", raising=False)
    monkeypatch.delenv("OPIK_ENABLED", raising=False)
    return Trace("test", "mock", "mock")


def test_pubmed_queries_for_rcts_and_prunes_nonmatching_metadata(trace,monkeypatch):
    def request(_,label,method,url,*,params):
        response=requests.Response()
        response.status_code=200
        if label=="pubmed.search":
            assert params["retmax"]==50
            assert '"Randomized Controlled Trial"[pt]' in params["term"]
            response._content=b'{"esearchresult":{"idlist":["1","2","3","4"],"count":"59"}}'
        else:
            response._content=b'<Set><PubmedArticle id="1"/><PubmedArticle id="2"/><PubmedArticle id="3"/><PubmedArticle id="4"/></Set>'
        return response
    def article(node):
        key=node.get("id")
        return Record(id="PMID"+key,origin="Public",via="PubMed",title="Study",abstract="",
                      url=f"https://pubmed.ncbi.nlm.nih.gov/{key}/",
                      year={"1":2015,"2":2014,"3":2020,"4":None}[key],
                      types="Review" if key=="3" else retrieval.RCT_PUBLICATION_TYPE)
    monkeypatch.setattr(retrieval,"request",request)
    monkeypatch.setattr(retrieval,"parse_article",article)
    monkeypatch.setattr(trace,"wait",lambda _:None)
    result=retrieval.pubmed(DEFAULT,False,50,trace)
    assert result.status=="partial"
    assert [row.id for row in result.records]==["PMID1","PMID4"]
    assert "Pre-screened 2" in result.note


def test_publication_dates_use_reported_precision_and_preserve_legacy_years():
    article=fromstring("""<PubmedArticle><MedlineCitation><PMID>123</PMID><Article>
        <Journal><JournalIssue><PubDate><Year>2024</Year><Month>May</Month></PubDate></JournalIssue></Journal>
        <ArticleTitle>Example trial</ArticleTitle>
        <ArticleDate DateType="Electronic"><Year>2024</Year><Month>04</Month><Day>09</Day></ArticleDate>
        </Article></MedlineCitation></PubmedArticle>""")
    assert retrieval.parse_article(article).publication_label=="2024-04-09"
    article.find("MedlineCitation/Article").remove(article.find(".//ArticleDate"))
    assert retrieval.parse_article(article).publication_label=="2024-05"
    assert retrieval.publication_date("2024/02/29")=="2024-02-29"
    assert retrieval.publication_date("2024")=="2024"
    record=Record(id="PMID123",origin="Public",via="PubMed",title="Saved report",year=2024,
                  abstract="",url="https://pubmed.ncbi.nlm.nih.gov/123/")
    assert record.publication_label=="2024"


def test_public_window_label_uses_saved_dates():
    window=(date(2021,12,11),date(2026,12,11))
    saved=Report(question="Which recent PubMed trials qualify?",scope=DEFAULT,date="2026-12-11",
                 provider="mock",model="mock",sources=[Source(name="PubMed",status="complete",
                 note='Query ("2021/12/11"[dp] : "2026/12/11"[dp]).')])
    assert saved.public_search_date_note=="Search date 11 Dec 2026 · Recent (last five years) 11 Dec 2021 to 11 Dec 2026, inclusive"
    saved.sources[0].publication_window=window
    saved.sources[0].note="Other coverage details."
    assert saved.public_search_date_note.endswith("11 Dec 2021 to 11 Dec 2026, inclusive")
    saved.sources[0].publication_window=(date(2015,1,1),window[1])
    assert "Publication window 01 Jan 2015" in saved.public_search_date_note


@pytest.mark.parametrize(("wording","expected"),[
    ("Which trials used metformin?",None),
    ("Which trials enrolled in 2020 participants?",None),
    ("Which trials were published between 2017 and 2020?",(date(2017,1,1),date(2020,12,31))),
    ("Which trials were published in 2022?",(date(2022,1,1),date(2022,12,31))),
    ("Which trials were published after 2020 and before 2024?",(date(2021,1,1),date(2023,12,31))),
    ("Which trials were published before 2020?",(date(1900,1,1),date(2019,12,31))),
    ("Which trials were published since 2019-12-11?",(date(2019,12,11),date(2026,12,11))),
    ("Which trials were published in the past 3 years?",(date(2023,12,11),date(2026,12,11))),
])
def test_explicit_publication_window(wording,expected):
    assert retrieval.requested_publication_window(wording,date(2026,12,11))==expected


def test_explicit_window_reaches_pubmed_and_europe_pmc(trace,monkeypatch):
    window=(date(2017,1,1),date(2020,12,31))
    seen=[]

    def request(_,label,method,url,*,params):
        response=SimpleNamespace(json=lambda:{"esearchresult":{"idlist":[],"count":"0"}})
        if label=="pubmed.search":
            assert '("2017/01/01"[dp] : "2020/12/31"[dp])' in params["term"]
        else:
            assert "FIRST_PDATE:[2017-01-01 TO 2020-12-31]" in params["query"]
            response=SimpleNamespace(json=lambda:{"hitCount":0,"resultList":{"result":[]}})
        seen.append(label)
        return response

    monkeypatch.setattr(retrieval,"request",request)
    monkeypatch.setattr(workflow,"web_search",lambda *_:Source(name="Tavily",status="empty",note=""))
    report=workflow.run("Which PubMed trials of metformin reported cardiovascular outcomes from 2017 to 2020?",
                        DEFAULT,"Public",False,50,False,MockModel(),trace)
    assert seen==["pubmed.search","europe_pmc.search"]
    assert report.public_window==window
    assert date.today().strftime("%d %b %Y") in report.public_search_date_note
    assert "01 Jan 2017 to 31 Dec 2020" in report.public_search_date_note


@pytest.mark.parametrize("status",["empty","unavailable"])
@pytest.mark.parametrize("mode",["PubMedOnly","BothPubMed"])
def test_pubmed_only_uses_full_limit_and_never_falls_back(trace,monkeypatch,status,mode):
    def pubmed(scope,period,limit,trace,plan):
        assert limit==50
        return Source(name="PubMed",status=status,note="Mock PubMed result.")

    def unexpected(*args):
        pytest.fail("PubMed-only screening called another source")

    monkeypatch.setattr(workflow,"pubmed",pubmed)
    for name in ("europe_pmc","web_search"):
        monkeypatch.setattr(workflow,name,unexpected)
    local=Source(name="Local RAG",status="empty",note="Mock local result.")
    monkeypatch.setattr(workflow,"synthetic",(lambda *_:local) if mode=="BothPubMed" else unexpected)
    report=workflow.run("What do PubMed trials report about metformin and cardiovascular outcomes?",
                        DEFAULT,mode,False,50,True,MockModel(),trace)
    assert report.public_limit==50
    expected=[("Local RAG","empty")] if mode=="BothPubMed" else []
    assert [(source.name,source.status) for source in report.sources]==[*expected,("PubMed",status)]


def test_custom_pubmed_query_uses_concepts_and_screening_alias():
    scope=core.Scope(population="Adults with a history of smoking",
                     treatment="Low-dose CT screening",outcome="Lung cancer mortality")
    query=retrieval.pubmed_query(scope)
    assert '"ldct"[tiab]' in query and '"mortality"[tiab]' in query
    assert '"Randomized Controlled Trial"[pt]' in query
    assert "history of smoking" not in query
    passages={1:"The study evaluated low-dose computed tomography screening."}
    assert treatment_cited("Participants were assigned to CT screening or usual care.",passages,scope)
    assert treatment_cited("The intervention was LDCT screening.",{},scope)
    assert not treatment_cited("Participants were assigned to mammography screening.",passages,scope)
    record=Record(id="fixture",origin="Public",via="test",year=2020,title="Screening trial",
                  abstract="This is a randomized trial among 4,052 adults with a history of smoking.",
                  url="https://example.org/trial")
    facts,total=explicit_rules(record,scope)
    assert total==4052 and facts["total"].state=="pass"


def test_pubmed_plan_requires_literal_terms_and_preserves_trial_filters():
    from datetime import date
    from pydantic import ValidationError
    from screener.query_plan import PubMedPlan

    with pytest.raises(ValidationError):
        PubMedPlan(intervention_terms=['dapagliflozin" OR review[pt]'],outcome_terms=["heart failure"])
    plan=PubMedPlan(intervention_terms=[" Dapagliflozin ","Farxiga","DAPAGLIFLOZIN"],
                    outcome_terms=["heart failure hospitalization"])
    scope=DEFAULT.model_copy(update={"treatment":"dapagliflozin","outcome":"heart failure hospitalization"})
    query=retrieval.pubmed_query(scope,True,date(2026,12,10),plan=plan)
    assert query==('("type 2 diabetes"[tiab] OR "type II diabetes"[tiab] OR "t2dm"[tiab] OR "diabetes"[tiab]) AND '
                   '("dapagliflozin"[tiab] OR "farxiga"[tiab]) AND '
                   '("heart failure hospitalization"[tiab] OR "heart failure hospitalisation"[tiab] OR '
                   '"hospitalisation for heart failure"[tiab] OR "hospitalization for heart failure"[tiab]) '
                   'AND "Randomized Controlled Trial"[pt] AND ("2021/12/10"[dp] : "2026/12/10"[dp])')


def test_europe_pmc_keeps_reviewed_terms_in_or_groups(trace,monkeypatch):
    from screener.query_plan import PubMedPlan

    plan=PubMedPlan(intervention_terms=["empagliflozin","dapagliflozin"],
                    outcome_terms=["heart failure hospitalisation"])
    def request(*args,params,**kwargs):
        assert '(TITLE_ABS:"empagliflozin" OR TITLE_ABS:"dapagliflozin")' in params["query"]
        assert 'TITLE_ABS:"hospitalization for heart failure"' in params["query"]
        return SimpleNamespace(json=lambda:{"hitCount":0,"resultList":{"result":[]}})
    monkeypatch.setattr(retrieval,"request",request)
    assert retrieval.europe_pmc(DEFAULT,False,10,trace,[],plan).status=="empty"


ASPIRIN_QUESTION = "In adults with type 2 diabetes, what do trials report about aspirin and cardiovascular events?"
ASPIRIN_SCOPE = core.Scope(population="Adults with type 2 diabetes",treatment="Aspirin (low-dose, for prevention)",
                           outcome="Cardiovascular events (myocardial infarction, stroke, cardiovascular death, MACE)")


def test_aspirin_query_preserves_population_and_composite():
    from screener.query_plan import PubMedPlan

    narrowed = ASPIRIN_SCOPE.model_copy(update={"outcome":"myocardial infarction"})
    with pytest.raises(Failure,match="Set Outcome"):
        workflow.validate_screening_question(ASPIRIN_QUESTION,narrowed)
    workflow.validate_screening_question(ASPIRIN_QUESTION,ASPIRIN_SCOPE)
    plan = PubMedPlan(intervention_terms=["aspirin"],outcome_terms=["mi"])
    for formatter in (lambda term:f'"{term}"[tiab]', lambda term:f'TITLE_ABS:"{term}"'):
        for choice in (None,plan):
            query = retrieval.literature_terms(ASPIRIN_SCOPE,formatter,choice)
            assert all(formatter(term) in query for term in ("diabetes","aspirin","myocardial infarction","mace","stroke"))
            assert formatter("mi") not in query


@pytest.mark.parametrize("intervention", ["Aspirin (low-dose, for prevention)", "Low-dose aspirin for primary prevention"])
def test_aspirin_trial_reports_comparison_but_diabetes_type_needs_review(intervention):
    record = Record(id="example",origin="Public",via="PubMed",title="Example aspirin trial",year=2018,
                    abstract="We randomly assigned adults who had diabetes but no evident cardiovascular disease "
                    "to receive aspirin at a dose of 100 mg daily or matching placebo. "
                    "The primary efficacy outcome was a serious vascular event, including stroke. "
                    "A total of 15,480 participants underwent randomization.",
                    url="https://example.org/trial")
    result = screen(record,ASPIRIN_SCOPE.model_copy(update={"treatment":intervention}),MockModel())
    assert result.verdict=="Needs review" and result.total==15480
    assert result.facts["treatment"].state==result.facts["outcome"].state=="pass"
    assert "does not specify the type" in result.facts["population"].reason


@pytest.mark.parametrize(("abstract","failed_rule"), [
    ("This trial is assessing whether aspirin prevents cardiovascular events. "
     "This paper describes the methods and baseline characteristics of the randomized participants.", "outcome"),
    ("We analyzed the benefit-risk profile of rivaroxaban in patients with nonvalvular atrial fibrillation "
     "or venous thromboembolism. The analysis also compared rivaroxaban with aspirin.", "population"),
])
def test_aspirin_scope_excludes_methods_and_off_topic_secondary_analysis(abstract, failed_rule):
    record=Record(id="example",origin="Public",via="PubMed",title="Study reports",
                  year=2018,abstract=abstract,url="https://example.org/trial")
    scope=ASPIRIN_SCOPE.model_copy(update={"treatment":"Low-dose aspirin for primary prevention"})
    result=screen(record,scope,MockModel())
    assert result.verdict=="Exclude"
    assert result.facts[failed_rule].state=="fail"
    assert result.facts[failed_rule].quote in record.abstract


@pytest.mark.parametrize("types,year", [("Case Reports, case-report",2020),("Meta-Analysis",2020),
                                        ("Observational Study",2020),("",2099)])
def test_europe_pmc_definite_exclusions_have_compact_email_rows(types,year):
    record = Record(id="example",origin="Public",via="Europe PMC",title="Example ineligible record",
                    year=year,abstract="",types=types,url="https://example.org/study")
    decision = screen(record,ASPIRIN_SCOPE,MockModel())
    assert decision.verdict=="Exclude"
    summary = Report(question=ASPIRIN_QUESTION,scope=ASPIRIN_SCOPE,date="2026-12-10",
                     provider="test",model="test",rows=[decision],summaries={"Public":Summary(claims=[])})
    for body in (summary.plain(),delivery.render_email(summary)):
        assert "Excluded studies" in body and "Failed rule" in body
        assert "Example ineligible record" in body and "Criterion was not assessed" not in body


def test_scope_rejects_search_syntax_in_intervention_field(trace,monkeypatch):
    scope=DEFAULT.model_copy(update={"treatment":"SGLT2 inhibitors | dapagliflozin"})
    monkeypatch.setattr(workflow,"pubmed",lambda *_:pytest.fail("invalid scope reached PubMed"))
    with pytest.raises(Failure,match="one concept per Research scope"):
        workflow.run("What outcomes do randomized trials report?",scope,"Public",False,10,False,MockModel(),trace)


def test_custom_search_accepts_drug_class_names_and_spelling_variants():
    scope=core.Scope(population="Adults with type 2 diabetes",treatment="SGLT2 inhibitors",
                     outcome="Heart failure hospitalisation")
    query=retrieval.pubmed_query(scope)
    assert '"sglt2"[tiab] OR' in query and '"dapagliflozin"[tiab]' in query
    assert '("hospitalisation"[tiab] OR "hospitalization"[tiab])' in query
    assert treatment_cited("Participants were randomized to dapagliflozin or placebo.",{},scope)
    assert not treatment_cited("Participants were randomized to metformin or placebo.",{},scope)


def test_summary_distinguishes_composite_and_component_effect_estimates():
    source=("The composite of cardiovascular death or hospitalization for heart failure "
            "(HR 0.83) and hospitalization for heart failure alone (HR 0.73) were reported separately.")
    assert conflates_heart_failure_endpoint("Hospitalization for heart failure had an HR of 0.83.",source)
    assert not conflates_heart_failure_endpoint("Hospitalization for heart failure had HR 0.73.",source)
    assert not conflates_heart_failure_endpoint("Heart failure hospitalization or cardiovascular death had HR 0.83.",source)


def test_critic_keeps_a_matching_group_with_additional_risk_factors():
    from screener.agents import objects_to_matching_subgroup

    scope=core.Scope(population="Adults with type 2 diabetes",treatment="SGLT2 inhibitors",
                     outcome="Heart failure hospitalisation")
    finding=CriticFinding(target="eligibility",record_id="fixture",claim_excerpt="",
                          reason="Patients with cardiovascular risk are narrower than the requested population.",
                          source_excerpt="Patients with type 2 diabetes at cardiovascular risk")
    assert objects_to_matching_subgroup(finding,scope)
    assert not objects_to_matching_subgroup(
        finding.model_copy(update={"reason":finding.reason+" Age is unreported."}),scope)


def test_background_claim_does_not_establish_reported_outcome():
    scope=core.Scope(population="Adults",treatment="Low-dose CT screening",outcome="Lung cancer mortality")
    background="Low-dose CT screening can decrease lung cancer mortality."
    comparison="The trial enrolled 200 adults who were randomized to low-dose CT screening or usual care."
    record=Record(id="fixture",origin="Public",via="test",year=2020,title="Quality of life trial",
                  abstract=background+" "+comparison,url="https://example.org/trial")
    class Extractor:
        attempts=0

        def ask(self,role,prompt,payload,schema):
            self.attempts+=1
            passages=payload["source"]
            method_id=next(key for key,value in passages.items() if value==comparison)
            background_id=next(key for key,value in passages.items() if value==background)
            passed={"state":"pass","reason":"Cited source","sentence_id":method_id}
            return LocatedExtraction(human=passed,randomized=passed,population=passed,treatment=passed,
                                     outcome={**passed,"sentence_id":background_id},total=200,total_sentence_id=method_id)
    model=Extractor()
    decision=screen(record,scope,model)
    assert decision.verdict=="Screening incomplete" and decision.facts["outcome"].state=="unknown"
    assert model.attempts==2
    report=Report(question="What effects do eligible trials report?",scope=scope,date="2026-12-10",
                  provider="test",model="test",rows=[decision],summaries={"Public":Summary(claims=[])})
    assert not report.cleared
    assert "lacked a verifiable citation" not in report.plain()


def test_critic_discards_findings_without_verbatim_support(trace):
    row=next(screen(r,DEFAULT,MockModel()) for r in synthetic("metformin",DEFAULT,trace).records if r.id=="SYN001")
    claim="No confidence interval or p value is reported in this abstract."
    exact=Summary(claims=[Claim(record_id="SYN001",statement=claim,quotes=[claim])])
    class CriticModel:
        def ask(self,*args):
            return Critique(issues=[
                CriticFinding(target="summary",record_id="SYN001",reason="Missing CI is inaccurate",
                              claim_excerpt=claim,source_excerpt="A confidence interval is reported."),
                CriticFinding(target="summary",record_id="SYN001",reason="Wrong comparator",
                              claim_excerpt="versus usual care alone",source_excerpt=claim),
                CriticFinding(target="summary",record_id="SYN001",reason="Add an uncertainty estimate",
                              claim_excerpt=claim,source_excerpt=claim),
            ])
    assert critique([row],exact,CriticModel(),"What outcomes were reported?",DEFAULT)==[]


@pytest.mark.parametrize("abstract",[
    ("Adults with type 2 diabetes treated with up to three glucose-lowering medications "
     "(metformin, a sulfonylurea, and/or an SGLT2 inhibitor) were randomly assigned "
     "to oral orforglipron or injectable insulin glargine."),
    ("We assessed four glucose-lowering medications added to metformin in adults with type 2 diabetes. "
     "The randomly assigned therapies were insulin glargine, glimepiride, liraglutide, and sitagliptin."),
])
def test_metformin_as_background_is_out_of_scope(abstract):
    record=Record(id="PMID1",origin="Public",via="PubMed",year=2026,
                  title="Cardiovascular safety of glucose-lowering drugs",abstract=abstract,
                  url="https://pubmed.ncbi.nlm.nih.gov/1/")
    decision=screen(record,DEFAULT,MockModel())
    assert decision.verdict=="Exclude"
    assert decision.facts["treatment"].quote in abstract


def test_oauth_sender_mismatch_never_dispatches(tmp_path,monkeypatch):
    token=tmp_path/"token.json"
    token.write_text('{"sender_email":"new-sender@example.com"}',encoding="utf8")
    monkeypatch.setenv("GMAIL_OAUTH_TOKEN_FILE",str(token))
    monkeypatch.setattr(delivery.Credentials,"from_authorized_user_info",
                        lambda *args:type("Credentials",(),{"valid":True})())
    monkeypatch.setattr(delivery.requests,"post",lambda *args,**kwargs:pytest.fail("unexpected dispatch"))
    assert delivery.gmail_sender()=="new-sender@example.com"
    with pytest.raises(delivery.DefiniteFailure,match="connected Gmail account has changed"):
        delivery.gmail_send(b"From: old-sender@example.com\r\n\r\nBody")


def test_opik_replay_exports_only_allowlisted_metadata(tmp_path,monkeypatch):
    run_id="0"*32
    folder=tmp_path/"traces"
    folder.mkdir()
    event={"provider":"mock","model":"test","time":1_790_000_000,"duration_ms":500,
           "stage":"pubmed.fetch","status":"error","attempt":3,"request_headers":"fake secret"}
    (folder/f"{run_id}.jsonl").write_text(json.dumps(event)+"\n",encoding="utf8")
    spans=[]
    def span(name,start_time,end_time,metadata):
        spans.append(SimpleNamespace(name=name,start_time=start_time,end_time=end_time,metadata=metadata))
    remote=SimpleNamespace(id="trace-id",name="literature_screen.replay",span=span)
    client=SimpleNamespace(trace=lambda **_:remote,flush=lambda **_:True,
                           get_trace_content=lambda _:remote,search_spans=lambda **_:spans)
    monkeypatch.setattr(export_traces,"RUNTIME",tmp_path)
    monkeypatch.setattr(export_traces,"opik_client",lambda:client)
    monkeypatch.setattr("sys.argv",["export_traces",run_id])
    export_traces.main()
    exported=json.loads((tmp_path/"opik"/f"{run_id}.json").read_text(encoding="utf8"))
    assert exported["opik_trace_id"]=="trace-id" and exported["spans"][0]["metadata"]=={
        "status":"error","duration_ms":500,"attempt":3}
    assert (spans[0].end_time-spans[0].start_time).total_seconds()==0.5


def test_opik_live_sends_completed_named_spans_once(tmp_path,monkeypatch):
    spans=[]
    traces=[]
    remote=SimpleNamespace(span=lambda **span:spans.append(span))
    def create(**trace):
        traces.append(trace)
        return remote
    monkeypatch.setattr(core,"RUNTIME",tmp_path)
    monkeypatch.setattr(core,"opik_client",lambda:SimpleNamespace(trace=create,flush=lambda **_:True))
    trace=Trace("test-opik","mock","mock")
    with trace.span("orchestrator"):
        with pytest.raises(TimeoutError):
            with trace.span("retrieval"):
                trace.emit("retrieval.retry","retry",attempt=1)
                raise TimeoutError("Do not export this exception message")
    assert not spans and not traces
    trace.finish()
    parent,child,retry=spans
    assert len(traces)==1 and traces[0]["start_time"]<=traces[0]["end_time"]
    assert [span["name"] for span in spans]==["orchestrator","retrieval","retrieval.retry"]
    assert child["parent_span_id"]==parent["id"] and retry["parent_span_id"]==child["id"]
    assert all(span["start_time"]<=span["end_time"] for span in spans)
    assert child["output"]=={"status":"error","error_type":"TimeoutError"}


def test_fixture_rules(trace):
    rows = [screen(r, DEFAULT, MockModel()) for r in synthetic("metformin", DEFAULT, trace).records]
    by_id = {r.record.id: r for r in rows}
    assert {k for k,v in by_id.items() if v.verdict=="Include"} == {"SYN001","SYN002","SYN008"}
    assert by_id["SYN003"].verdict=="Needs review"
    assert all(by_id[k].verdict=="Exclude" for k in ("SYN004","SYN005","SYN006","SYN007"))
    assert by_id["SYN006"].total==50
    forged = Summary(claims=[Claim(record_id="SYN001",statement="99 events",quotes=["invented quote"])])
    assert validate_summary(rows, forged)


@pytest.mark.parametrize("question",[
    "What do the eligible synthetic trials report about metformin and cardiovascular outcomes?",
    "Which synthetic studies qualify under the screening rules?",
])
def test_assignment_synthetic_examples_without_model_calls(trace,question):
    mode,recent=workflow.question_route(question)
    report=workflow.run(question,DEFAULT,mode,recent,50,False,MockModel(),trace)
    assert report.cleared
    assert {row.record.id:row.verdict for row in report.rows}=={
        "SYN001":"Include","SYN002":"Include","SYN003":"Needs review","SYN004":"Exclude",
        "SYN005":"Exclude","SYN006":"Exclude","SYN007":"Exclude","SYN008":"Include"}
    summary=report.summaries["Synthetic"]
    assert "mixed cardiovascular findings" in summary.overall
    assert "no confidence intervals or p-values" in summary.overall
    correct_counts={"SYN001":"12 of 120", "SYN002":"24 of 160", "SYN008":"6 of 80"}
    comparator_counts={"SYN001":"20 of 120", "SYN002":"16 of 160", "SYN008":"7 of 80"}
    for claim in summary.claims:
        assert f"{correct_counts[claim.record_id]} in the metformin group" in claim.statement
        assert f"{comparator_counts[claim.record_id]} in the placebo group" in claim.statement
    if question.startswith("Which"):
        assert "3 included, 4 excluded, 1 needs review" in report.overall_takeaway("Synthetic")[0]
    assert all(row["Source excerpt"] for row in report.exclusions("Synthetic"))


def test_post_trial_record_linkage_is_outside_randomized_trial_scope():
    record=Record(id="PMID38772405",origin="Public",via="PubMed",year=2024,
                  title="Post-trial monitoring of a randomised controlled trial (UKPDS 91)",
                  abstract="An extended follow-up of these participants was done by linking them to their routinely collected data.",
                  types="Randomized Controlled Trial",url="https://pubmed.ncbi.nlm.nih.gov/38772405/")
    decision=screen(record,DEFAULT,MockModel())
    assert decision.verdict=="Exclude"
    assert "post-trial record-linkage" in decision.facts["randomized"].reason
    assert decision.facts["randomized"].quote==record.abstract


@pytest.mark.parametrize("recover",[True,False])
def test_backoff(trace, monkeypatch, recover):
    attempts=[]
    waiting=[]
    def mock(*args,**kwargs):
        attempts.append(1)
        if not recover or len(attempts)<3:
            raise requests.Timeout()
        response=requests.Response()
        response.status_code=200
        return response
    monkeypatch.setattr(requests,"request",mock)
    monkeypatch.setattr(core.time,"sleep",waiting.append)
    if recover:
        assert core.request(trace,"example","GET","https://example.org").ok
    else:
        with pytest.raises(Failure,match="retry budget exhausted"):
            core.request(trace,"example","GET","https://example.org")
    assert len(attempts)==3 and waiting==[1,2]


def test_empty_source(trace, monkeypatch):
    monkeypatch.setattr(workflow,"pubmed",lambda *_:Source(name="PubMed",status="empty",note="Zero matches."))
    monkeypatch.setattr(workflow,"europe_pmc",lambda *_:Source(name="Europe PMC",status="empty",note="Zero matches."))
    monkeypatch.setattr(workflow,"web_search",lambda *_:Source(name="Tavily",status="empty",note="Zero matches."))
    report=workflow.run("Which eligible trials report outcomes?",DEFAULT,"Public",True,3,False,MockModel(),trace)
    assert report.cleared and "No retrieved record met" in report.plain()
    assert [s.name for s in report.sources]==["PubMed","Europe PMC","Tavily"]


@pytest.mark.parametrize("status, expected_waits, detail", [
    (401, [], "credentials rejected"),
    (429, [1, 2], "rate limit or quota reached"),
    (503, [1, 2], "service temporarily unavailable"),
])
def test_gemini_http_failure_stops_screening(trace, monkeypatch, status, expected_waits, detail):
    record = Record(id="PMID42", origin="Public", via="PubMed", title="Example",
                    year=2024, abstract="Example abstract.", url="https://pubmed.ncbi.nlm.nih.gov/42/")
    monkeypatch.setattr(workflow, "pubmed", lambda *_: Source(
        name="PubMed", status="complete", note="", records=[record]))
    monkeypatch.setattr(workflow, "screen", lambda record, scope, model: model.ask(
        "Eligibility", "Return a summary.", record.abstract, Summary))
    monkeypatch.setattr(workflow, "europe_pmc", lambda *_: pytest.fail("Unexpected fallback"))
    monkeypatch.setattr(workflow, "web_search", lambda *_: pytest.fail("Unexpected fallback"))
    monkeypatch.setattr(workflow, "draft", lambda *_: pytest.fail("Unexpected synthesis"))
    attempts = []
    waits = []

    def fail_request(*args, **kwargs):
        attempts.append(1)
        response = requests.Response()
        response.status_code = status
        return response

    monkeypatch.setattr(requests, "request", fail_request)
    monkeypatch.setattr(trace, "wait", waits.append)
    report = workflow.run("Which eligible PubMed trials report outcomes?", DEFAULT,
                          "Public", False, 50, True, Model("Gemini", "mock", trace), trace)
    assert len(attempts) == len(expected_waits) + 1 and waits == expected_waits
    assert [source.name for source in report.sources] == ["PubMed"]
    assert report.rows == [] and not report.cleared
    assert f"HTTP {status} ({detail})" in report.problems[0]
    assert "processed 0 of 1" in report.problems[1]
    events = [json.loads(line) for line in next(core.RUNTIME.rglob("*.jsonl")).read_text().splitlines()]
    assert sum(event.get("http_status") == status and event["status"] == "error"
               and event.get("attempt") is not None for event in events) == len(attempts)


def test_two_europe_pmc_eligible_records_stop_fallback(trace, monkeypatch):
    local=next(r for r in synthetic("metformin",DEFAULT,trace).records if r.id=="SYN001")
    public=local.model_copy(update={"id":"PMID42","origin":"Public","via":"Europe PMC"})
    monkeypatch.setattr(workflow,"pubmed",lambda *_:Source(name="PubMed",status="unavailable",note="Mock outage."))
    second=public.model_copy(update={"id":"PMID43"})
    monkeypatch.setattr(workflow,"europe_pmc",lambda *_:Source(name="Europe PMC",status="complete",note="",records=[public,second]))
    monkeypatch.setattr(workflow,"web_search",lambda *_:pytest.fail("Tavily should not run after eligible literature."))
    monkeypatch.setattr(workflow,"draft",lambda *args,**kwargs:None)
    report=workflow.run("Which eligible trials report outcomes?",DEFAULT,"Public",False,3,False,MockModel(),trace)
    assert [s.name for s in report.sources]==["PubMed","Europe PMC"]
    assert report.rows[0].verdict=="Include"


@pytest.mark.parametrize("enabled",[True,False])
def test_web_toggle_with_enough_eligible_pubmed_records(trace,monkeypatch,enabled):
    local=next(r for r in synthetic("metformin",DEFAULT,trace).records if r.id=="SYN001")
    public=local.model_copy(update={"id":"PMID42","origin":"Public","via":"PubMed"})
    second=public.model_copy(update={"id":"PMID43"})
    web=public.model_copy(update={"id":"WEB-42","via":"Tavily web search"})
    monkeypatch.setattr(workflow,"pubmed",lambda *_:Source(name="PubMed",status="complete",note="",records=[public,second]))
    monkeypatch.setattr(workflow,"europe_pmc",lambda *_:pytest.fail("No literature fallback needed."))
    monkeypatch.setattr(workflow,"web_search",lambda *_:Source(name="Tavily",status="complete",note="",records=[web]))
    monkeypatch.setattr(workflow,"draft",lambda *args,**kwargs:None)
    report=workflow.run("Which eligible PubMed trials report outcomes?",DEFAULT,"Public",False,4,enabled,MockModel(),trace)
    assert [s.name for s in report.sources]==(["PubMed","Tavily"] if enabled else ["PubMed"])
    assert [row["Source"] for row in report.evidence_table("Public")]==(
        ["PubMed","PubMed","Tavily web search"] if enabled else ["PubMed","PubMed"]
    )


@pytest.mark.parametrize("pubmed_checked,europe_checked,expected",
                         [(35,10,[35,10,5]),(32,10,[35,13,8])])
def test_shared_public_cap_rolls_unused_candidates_to_fallback(trace,monkeypatch,pubmed_checked,europe_checked,expected):
    local=next(r for r in synthetic("metformin",DEFAULT,trace).records if r.id=="SYN001")
    public=local.model_copy(update={"id":"PMID42","origin":"Public","via":"PubMed"})
    limits=[]

    def pubmed(scope,recent,limit,trace,plan):
        limits.append(limit)
        return Source(name="PubMed",status="partial",note="",records=[public],candidates_checked=pubmed_checked)

    def europe(scope,recent,limit,trace,known,plan):
        limits.append(limit)
        assert known==[public]
        return Source(name="Europe PMC",status="partial",note="",candidates_checked=europe_checked)

    def tavily(scope,trace,known,reason,limit):
        limits.append(limit)
        assert "1 eligible" in reason
        return Source(name="Tavily",status="empty",note="",candidates_checked=limit)

    monkeypatch.setattr(workflow,"pubmed",pubmed)
    monkeypatch.setattr(workflow,"europe_pmc",europe)
    monkeypatch.setattr(workflow,"web_search",tavily)
    monkeypatch.setattr(workflow,"draft",lambda *args,**kwargs:None)
    report=workflow.run("Which eligible PubMed trials report outcomes?",DEFAULT,"Public",False,50,False,MockModel(),trace)
    assert limits==expected
    assert report.public_limit==report.public_candidates_checked==50
    assert len(report.rows)==1
    assert "50 of 50 allowed" in report.plain()


def test_single_candidate_cap_stops_fallback_when_spent(trace,monkeypatch):
    monkeypatch.setattr(workflow,"pubmed",lambda *_:Source(
        name="PubMed",status="partial",note="",candidates_checked=1))
    monkeypatch.setattr(workflow,"europe_pmc",lambda *_:pytest.fail("Budget already spent."))
    monkeypatch.setattr(workflow,"web_search",lambda *_:pytest.fail("Budget already spent."))
    report=workflow.run("Which eligible PubMed trials report outcomes?",DEFAULT,"Public",False,1,True,MockModel(),trace)
    assert report.public_limit==report.public_candidates_checked==1


@pytest.mark.parametrize("europe_has_results",[True,False])
def test_thin_eligible_abstracts_trigger_fallback(trace,monkeypatch,europe_has_results):
    abstract=("This randomized trial enrolled 240 adults with type 2 diabetes. Participants were randomized "
              "to metformin or placebo. The primary outcome was cardiovascular death or stroke. "
              "Major bleeding was lower with metformin compared with placebo (2% vs 4%).")

    def study(id,source,details=""):
        return Record(id=id,origin="Public",via=source,title="Metformin trial",year=2021,
                      abstract=abstract+details,url=f"https://pubmed.ncbi.nlm.nih.gov/{id}/")

    pubmed_rows=[study("11","PubMed"),study("12","PubMed")]
    rich=" Stroke occurred in 12 participants receiving metformin and 20 receiving placebo."
    europe_rows=[study("13","Europe PMC",rich),study("14","Europe PMC",rich)] if europe_has_results else []
    monkeypatch.setattr(workflow,"pubmed",lambda *_: Source(name="PubMed",status="partial",note="",records=pubmed_rows))
    monkeypatch.setattr(workflow,"europe_pmc",lambda *_: Source(name="Europe PMC",status="partial",note="",records=europe_rows))
    monkeypatch.setattr(workflow,"web_search",lambda *args: Source(name="Tavily",status="empty",note=args[3]))
    monkeypatch.setattr(workflow,"draft",lambda *args,**kwargs:None)
    report=workflow.run("Which eligible PubMed trials report outcomes?",DEFAULT,"Public",False,50,False,MockModel(),trace)
    assert [source.name for source in report.sources]==(
        ["PubMed","Europe PMC"] if europe_has_results else ["PubMed","Europe PMC","Tavily"])
    assert "2 eligible; 0 with a reported comparison for the outcome" in report.sources[1].note
    assert all(row.verdict=="Include" for row in report.rows)


@pytest.mark.parametrize(("question","expected"),[
    ("What do eligible synthetic trials report about cardiovascular outcomes?",("Synthetic",False)),
    ("Which synthetic studies qualify under the screening rules?",("Synthetic",False)),
    ("Which recent PubMed trials investigate metformin and cardiovascular outcomes?",("Public",True)),
    ("Compare synthetic and PubMed findings",("Both",False)),
    ("What outcomes did metformin trials report?",("Both",False)),
])
def test_question_routing(question,expected):
    assert workflow.question_route(question)==expected


def test_unrelated_question_stops_before_retrieval(trace,monkeypatch):
    monkeypatch.setattr(workflow,"pubmed",lambda *_:pytest.fail("unexpected search"))
    with pytest.raises(Failure,match="Enter a clinical trial question"):
        workflow.run("What is cancer",DEFAULT,"Public",False,5,False,MockModel(),trace)
    question="Do screening trials of low-dose CT reduce lung cancer mortality?"
    with pytest.raises(Failure,match="Open Research scope"):
        workflow.validate_screening_question(question,DEFAULT)
    custom=core.Scope(population="adults at high risk of lung cancer",treatment="low-dose CT",outcome="lung cancer mortality")
    workflow.validate_screening_question(question,custom)
    workflow.validate_screening_question("Which synthetic studies qualify under the screening rules?",DEFAULT)


def test_weak_draft_stops_after_one_revision(trace, monkeypatch):
    seen=[]
    updates=[]
    monkeypatch.setattr(workflow,"summarize",lambda *a: Summary(claims=[]))
    def weak(*args):
        seen.append(1)
        return [Issue(target="summary",record_id="SYN001",reason="Unsupported conclusion")]
    monkeypatch.setattr(workflow,"critique",weak)
    report=workflow.run("What do the synthetic trials report?",DEFAULT,"Synthetic",False,3,False,
                        MockModel(),trace,updates.append)
    assert len(seen)==2 and not report.cleared
    assert updates[0].agent=="retrieval"
    assert [event.completed for event in updates if event.agent=="eligibility"][-1]==8
    assert [event.agent for event in updates[-4:]]==["synthesis","critique","synthesis","critique"]


def test_overall_summary_is_cited_reviewed_and_hidden_when_blocked(trace):
    from screener.agents import summarize
    from screener.email_format import render_email

    records=[r for r in synthetic("metformin",DEFAULT,trace).records if r.id in {"SYN001","SYN002"}]
    rows=[screen(r,DEFAULT,MockModel()) for r in records]
    assert len(rows)==2 and all(row.verdict=="Include" for row in rows)

    class SynthesisModel:
        def ask(self,role,prompt,evidence,schema):
            if role=="Summarizer":
                claims=[{"record_id":rid,"statement":"The trial compared outcomes.","sentence_ids":[1]}
                        for rid in evidence["passages"]]
                return schema.model_validate({"claims":claims})
            if role=="Overall summarizer":
                assert len(evidence["findings"])==2
                return schema.model_validate({"statement":"The trials reported mixed findings."})
            assert role=="Critic"
            assert evidence["overall"]=="The trials reported mixed findings."
            return schema.model_validate({"issues":[]})

    question="What cardiovascular outcomes did metformin trials report?"
    model=SynthesisModel()
    summary=summarize(rows,question,model)
    assert set(summary.record_ids)=={"SYN001","SYN002"}
    assert critique(rows,summary,model,question,DEFAULT)==[]
    missing=summary.model_copy(update={"overall":None})
    assert critique(rows,missing,model,question,DEFAULT)[0].record_id=="Overall summary"
    report=Report(question=question,scope=DEFAULT,date="2026-12-10",provider="test",model="mock",
                  rows=rows,summaries={"Synthetic":summary})
    for output in (report.plain(),render_email(report)):
        assert "Overall summary" in output
        assert "The trials reported mixed findings." in output and "SYN001" in output and "SYN002" in output
    report.problems=["An unresolved critique."]
    assert "The trials reported mixed findings." not in report.plain()
    assert "The trials reported mixed findings." not in render_email(report)
    takeaway, ids = report.overall_takeaway("Synthetic")
    assert "1 trial reported fewer events and 1 trial reported more events" in takeaway
    assert set(ids)=={"SYN001","SYN002"}


def review(ledger, run="run"):
    report=Report(question="What outcomes are reported?",scope=DEFAULT,date="2026-12-10",provider="Test",model="mock")
    ledger.put(run,"test@example.org","Review report","Exact body.",report)
    return ledger.latest(run)


def test_reject_and_changed_hash_send_nothing(tmp_path):
    ledger=Ledger(tmp_path/"ledger.db")
    row=review(ledger)
    send=lambda _:pytest.fail("send invoked without valid approval")
    with pytest.raises(Failure,match="checksum"):
        ledger.approve(row["id"],"changed",row["recipient"],send)
    ledger.transition(row["id"],{"ready"},"rejected")
    with pytest.raises(Failure):
        ledger.approve(row["id"],row["digest"],row["recipient"],send)


def test_concurrent_approval_sends_exact_bytes_once(tmp_path):
    ledger=Ledger(tmp_path/"ledger.db")
    row=review(ledger)
    sent=[]
    claimed=Event()
    release=Event()
    def transport(raw):
        sent.append(raw)
        claimed.set()
        assert release.wait(3)
        return "mock-receipt"
    with ThreadPoolExecutor() as pool:
        future=pool.submit(ledger.approve,row["id"],row["digest"],row["recipient"],transport)
        try:
            assert claimed.wait(3)
            second=review(ledger,"another")
            with pytest.raises(Failure,match="identical"):
                ledger.approve(second["id"],second["digest"],second["recipient"],transport)
        finally:
            release.set()
        assert future.result()=="accepted_by_gmail"
    assert sent==[row["mime"]]


def test_unknown_send_is_not_replayed(tmp_path):
    ledger=Ledger(tmp_path/"ledger.db")
    row=review(ledger)
    def uncertain(_):
        raise requests.Timeout()
    assert ledger.approve(row["id"],row["digest"],row["recipient"],uncertain)=="unknown"
    with pytest.raises(Failure):
        ledger.approve(row["id"],row["digest"],row["recipient"],lambda _:pytest.fail("replayed"))


def test_revised_version_invalidates_review_digest(tmp_path):
    ledger=Ledger(tmp_path/"ledger.db")
    original=review(ledger)
    report=Report.model_validate_json(original["report"])
    ledger.transition(original["id"],{"ready"},"revising")
    ledger.put(original["run"],original["recipient"],"Revised subject","Revised body.",report,original["id"])
    latest=ledger.latest(original["run"])
    reject_send=lambda _:pytest.fail("stale version dispatched")
    with pytest.raises(Failure):
        ledger.approve(original["id"],original["digest"],original["recipient"],reject_send)
    with pytest.raises(Failure,match="checksum"):
        ledger.approve(latest["id"],original["digest"],latest["recipient"],reject_send)
    assert ledger.approve(latest["id"],latest["digest"],latest["recipient"],lambda _:"mock")=="accepted_by_gmail"


def test_recipient_change_requires_fresh_approval_and_preserves_sender(tmp_path):
    from email import policy
    from email.parser import BytesParser

    ledger=Ledger(tmp_path/"ledger.db")
    original=review(ledger)
    destination="reviewer@example.org"
    ledger.update_envelope(original["id"],destination,"Updated subject",original["recipient"])
    latest=ledger.latest(original["run"])
    sent=[]
    with pytest.raises(Failure):
        ledger.approve(original["id"],original["digest"],original["recipient"],sent.append)
    with pytest.raises(Failure,match="checksum"):
        ledger.approve(latest["id"],original["digest"],destination,sent.append)
    assert not sent
    assert ledger.can_revise(original["run"])
    result=ledger.approve(latest["id"],latest["digest"],destination,
                          lambda raw: sent.append(raw) or "mock",sender=original["recipient"])
    assert result=="accepted_by_gmail" and sent==[latest["mime"]]
    msg=BytesParser(policy=policy.default).parsebytes(sent[0])
    assert msg["From"]==original["recipient"]
    assert msg["To"]==destination
    assert msg["Subject"]=="Updated subject"
    assert msg.get_body(preferencelist=("plain",)).get_content().strip()=="Exact body."
    html=msg.get_body(preferencelist=("html",)).get_content()
    assert "<strong>Research question</strong><br>" in html
    assert "Clinical literature screening report" in html


def test_legacy_email_format_upgrade_requires_new_approval(tmp_path):
    from screener.delivery import message_html

    ledger=Ledger(tmp_path/"ledger.db")
    latest=review(ledger)
    with ledger.tx() as db:
        legacy_id=ledger.store_review(db,"legacy",1,latest["recipient"],latest["subject"],
                                      latest["body"],latest["report"],"ready",latest["recipient"],None)
    old=ledger.latest("legacy")
    assert message_html(old["mime"]) is None
    ledger.update_envelope(legacy_id,old["recipient"],old["subject"],old["recipient"],format_report=True)
    upgraded=ledger.latest("legacy")
    assert upgraded["body"]==old["body"]
    assert upgraded["digest"]!=old["digest"]
    assert "<strong>Scope</strong>" in message_html(upgraded["mime"])
    with pytest.raises(Failure,match="checksum"):
        ledger.approve(upgraded["id"],old["digest"],old["recipient"],lambda _:pytest.fail("stale approval"))


def test_email_content_filters_both_formats_and_requires_new_approval(tmp_path,trace):
    from screener.delivery import message_html, review_content
    from screener.email_format import EmailContent

    synthetic_rows=[screen(r,DEFAULT,MockModel()) for r in synthetic("metformin",DEFAULT,trace).records]
    examples={row.verdict:row for row in synthetic_rows}
    public_rows=[]
    for verdict,fixture in examples.items():
        record=fixture.record.model_copy(update={"id":"PMID"+str(len(public_rows)+1),"origin":"Public",
                                                "title":f"Public {verdict} study","via":"PubMed",
                                                "url":"https://pubmed.ncbi.nlm.nih.gov/"+str(len(public_rows)+1)+"/"})
        public_rows.append(fixture.model_copy(update={"record":record}))
    public=next(row.record for row in public_rows if row.verdict=="Include")
    report=Report(question="Compare synthetic and PubMed findings",scope=DEFAULT,date="2026-12-10",
                  provider="Test",model="mock",rows=synthetic_rows+public_rows,
                  sources=[Source(name="PubMed",note="Public coverage",status="complete"),
                           Source(name="Local RAG",note="Local coverage",status="complete")],
                  summaries={"Public":Summary(claims=[Claim(record_id=public.id,statement="A public summary.",
                                                           quotes=[public.abstract.split(". ")[0]])]),
                             "Synthetic":Summary(claims=[Claim(record_id=examples["Include"].record.id,
                                                                statement="A synthetic summary.",
                                                                quotes=[examples["Include"].record.title])])})
    ledger=Ledger(tmp_path/"mail.db")
    recipient="test@example.org"
    old_id=ledger.put("test",recipient,"Test report",report.plain(),report)
    old=ledger.latest("test")
    selection=EmailContent(origins=("Public",),decisions=("Include","Needs review"),summary=False,coverage=False)
    ledger.update_envelope(old_id,recipient,old["subject"],recipient,content=selection)
    version=ledger.latest("test")
    assert review_content(version)==selection and version["digest"]!=old["digest"]
    assert Report.model_validate_json(version["report"])==report
    for body in (version["body"],message_html(version["mime"])):
        assert "Public Include study" in body and "Public Needs review study" in body
        assert "Public Exclude study" not in body and "synthetic evidence" not in body.lower()
        assert not any(row.record.id in body for row in synthetic_rows)
        assert "Public coverage" not in body and "A public summary." not in body
    summary_only=EmailContent(origins=("Public",),decisions=(),summary=True,coverage=False)
    ledger.update_envelope(version["id"],recipient,version["subject"],recipient,content=summary_only)
    latest=ledger.latest("test")
    for body in (latest["body"],message_html(latest["mime"])):
        assert "A public summary." in body and public.url in body
        assert "Public Include study" not in body and "Local coverage" not in body
    with pytest.raises(Failure):
        ledger.approve(version["id"],version["digest"],recipient,lambda _:pytest.fail("stale approval"))
    sent=[]
    assert ledger.approve(latest["id"],latest["digest"],recipient,
                          lambda raw:sent.append(raw) or "mock")=="accepted_by_gmail"
    assert sent==[latest["mime"]]


def test_web_fallback_uses_and_deduplicates_publisher_records(trace,monkeypatch):
    from screener import retrieval
    from screener.core import Record

    record=Record(id="known",origin="Public",via="PubMed",title="Known article",year=2024,
                  abstract="Source abstract",doi="10.1234/example",url="https://pubmed.ncbi.nlm.nih.gov/42/")
    monkeypatch.setenv("TAVILY_API_KEY","mock")
    class Result:
        def json(self):
            return {"results":[{"url":"https://www.bmj.com/known"},{"url":"https://www.bmj.com/new"},
                               {"url":"https://example.org/snippet"}]}
    monkeypatch.setattr(retrieval,"request",lambda *a,**k:Result())
    visited=[]
    def article(url,trace):
        visited.append(url)
        if url.endswith("/known"):
            return record.model_copy(update={"id":"WEB-known","url":url})
        return record.model_copy(update={"id":"WEB-new","url":url,"doi":"10.1234/new","via":"Publisher web search"})
    monkeypatch.setattr(retrieval,"article_page",article)
    result=retrieval.web_search(DEFAULT,trace,[record],"No eligible PubMed records",cap=2)
    assert visited==["https://www.bmj.com/known","https://www.bmj.com/new"]
    assert [item.id for item in result.records]==["WEB-new"]
    assert result.candidate_count==2


def test_web_article_parses_streamed_publisher_bytes(trace,monkeypatch):
    response=requests.Response()
    response.status_code=200
    response._content=(b"<meta name='citation_title' content='A randomized trial'>"
                       b"<meta name='citation_publication_date' content='2020'>"
                       b"<section class='abstract'>"
                       b"Participants were randomized to the assigned intervention or placebo in this study."
                       b"</section>")
    response._content_consumed=True
    monkeypatch.setattr(retrieval,"request",lambda *args,**kwargs:response)
    result=retrieval.article_page("https://www.bmj.com/example",trace)
    assert result and result.title=="A randomized trial" and result.year==2020


def test_dataset_replacement_removal_and_restore(trace,tmp_path,monkeypatch):
    import json

    from screener import datasets, settings

    monkeypatch.setattr(settings,"RUNTIME",tmp_path)
    monkeypatch.delenv(datasets.SETTING,raising=False)
    original=synthetic("metformin",DEFAULT,trace)
    assert len(original.records)==8
    record={"record_id":"LOCAL-1","title":"A new test study","abstract":"A placeholder for a study abstract."}
    raw=json.dumps({"records":[record]}).encode()
    datasets.replace_dataset("new-fixture.json",raw)
    with pytest.raises(Failure,match="unique record_id"):
        datasets.replace_dataset("bad.json",json.dumps({"records":[record,record]}).encode())
    active=synthetic("new study",DEFAULT,trace)
    assert [row.id for row in active.records]==["LOCAL-1"]
    assert "new-fixture.json" in active.note
    datasets.remove_dataset()
    assert synthetic("metformin",DEFAULT,trace).status=="unavailable"
    datasets.restore_dataset()
    assert len(synthetic("metformin",DEFAULT,trace).records)==8
    assert len(original.records)==8


def test_direct_local_request_differs_from_shared_link(monkeypatch):
    from screener.settings import is_local_request

    monkeypatch.delenv("SCREENER_SHARED",raising=False)
    local={"Host":"127.0.0.1:8501","Origin":"http://127.0.0.1:8501"}
    assert is_local_request(local)
    assert not is_local_request({**local,"CF-Connecting-IP":"203.0.113.1"})
    assert not is_local_request({**local,"Origin":"https://example.trycloudflare.com"})
    monkeypatch.setenv("SCREENER_SHARED","1")
    assert not is_local_request(local)
