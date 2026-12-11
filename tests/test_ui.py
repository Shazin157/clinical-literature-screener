from threading import Event
from types import SimpleNamespace

import screener.core as core
import screener.delivery as delivery
import screener.workflow as workflow
import screener.settings as settings
from screener.agents import Summary
from screener.query_plan import PubMedPlan
from streamlit.testing.v1 import AppTest


def test_exact_report_and_approval_ui(tmp_path, monkeypatch):
    monkeypatch.setattr(core,"RUNTIME",tmp_path)
    monkeypatch.setattr(delivery,"RUNTIME",tmp_path)
    monkeypatch.setattr(settings,"RUNTIME",tmp_path)
    monkeypatch.delenv("OPIK_ENABLED",raising=False)
    monkeypatch.setenv("GMAIL_TEST_RECIPIENT","test@example.org")
    monkeypatch.setenv("GMAIL_OAUTH_TOKEN_FILE",str(tmp_path/"token.json"))
    (tmp_path/"token.json").write_text('{"sender_email":"sender@example.com"}',encoding="utf8")
    sent=[]
    def fake_result(question,scope,mode,recent,cap,fallback,model,trace,progress,*,query_plan=None):
        assert (mode,recent,scope.outcome,cap)==("Public",True,"stroke",18)
        assert query_plan is None
        progress(workflow.Progress("retrieval","Fetching sources"))
        progress(workflow.Progress("eligibility","Screened record",1,1))
        progress(workflow.Progress("synthesis","Drafting findings"))
        progress(workflow.Progress("critique","Checking citations"))
        return workflow.Report(question=question,scope=scope,date="2026-12-10",provider=model.provider,
                               model=model.model,summaries={"Synthetic":Summary(claims=[])})
    monkeypatch.setattr(workflow,"run",fake_result)
    monkeypatch.setattr(delivery,"gmail_send",lambda raw:sent.append(raw) or "mock-receipt")
    app=AppTest.from_file("app.py",default_timeout=10).run()
    assert not app.exception
    app.text_input(key="research_question").set_value("What is cancer").run()
    assert next(button for button in app.button if button.label=="Start screening").proto.disabled
    assert any("Enter a clinical trial question" in notice.value for notice in app.info)
    app.text_input(key="research_question").set_value("Which synthetic studies qualify under the screening rules?").run()
    assert all(widget.key!="pubmed_window" for widget in app.selectbox)
    assert app.slider(key="pubmed_cap").proto.disabled and not app.sidebar.slider
    assert app.slider(key="pubmed_cap").label=="Maximum public records"
    app.radio(key="search_sources").set_value("Public").run()
    app.text_input(key="research_question").set_value(
        "Which recent PubMed trials investigate metformin and stroke?").run()
    assert any("Last five years" in item.value for item in app.caption)
    app.slider(key="pubmed_cap").set_value(18)
    scope_menu=next(section for section in app.expander if section.label=="Research scope")
    assert not scope_menu.toggle
    next(widget for widget in scope_menu.text_input if widget.label=="Outcome").set_value("stroke").run()
    app.toggle(key="custom_scope").set_value(False).run()
    assert all(next(widget for widget in app.text_input if widget.label==label).proto.disabled
               for label in ("Population","Intervention","Outcome"))
    assert any(c.value.startswith("Using assessment defaults") for c in app.caption)
    app.toggle(key="custom_scope").set_value(True).run()
    assert next(widget for widget in app.text_input if widget.label=="Outcome").value=="stroke"
    next(button for button in app.button if button.label=="Start screening").click().run()
    app.session_state["screening_job"].result.result(timeout=10)
    app.run()
    assert not app.exception and sent==[]
    row=delivery.Ledger().latest(app.query_params["run"][0])
    assert row["state"]=="ready"
    assert "Screening decisions" not in delivery.message_html(row["mime"])
    assert "<strong>Research question</strong>" in delivery.message_html(row["mime"])
    # A shared viewer can see a persisted report but has no email approval controls.
    monkeypatch.setenv("SCREENER_SHARED","1")
    shared=AppTest.from_file("app.py")
    shared.query_params["run"]=[row["run"]]
    shared.run()
    assert not shared.exception
    assert not any(button.label in {"Approve and send via Gmail","Reject this version","Update email preview"}
                   for button in shared.button)
    assert not any(section.label=="Request changes" for section in shared.expander)
    # Open the persisted review as a fresh browser session.
    monkeypatch.setattr(settings,"is_local_request",lambda _:True)
    app=AppTest.from_file("app.py")
    app.query_params["run"]=[row["run"]]
    app.run()
    assert not any(section.label=="Gmail connection" for section in app.expander)
    app.checkbox(key=f"mail_Exclude_{row['id']}").uncheck().run()
    assert next(button for button in app.button if button.label=="Approve and send via Gmail").proto.disabled
    next(widget for widget in app.text_input if widget.label=="To").set_value("reviewer@example.org")
    next(widget for widget in app.text_input if widget.label=="Subject").set_value("A revised subject").run()
    assert next(button for button in app.button if button.label=="Approve and send via Gmail").proto.disabled
    next(button for button in app.button if button.label=="Update email preview").click().run()
    row=delivery.Ledger().latest(row["run"])
    assert row["recipient"]=="reviewer@example.org" and row["subject"]=="A revised subject"
    assert "Exclude" not in delivery.review_content(row).decisions
    assert delivery.message_sender(row["mime"])=="sender@example.com"
    assert sent==[]
    app=AppTest.from_file("app.py")
    app.query_params["run"]=[row["run"]]
    app.run()
    next(button for button in app.button if button.label=="Approve and send via Gmail").click().run()
    assert not app.exception and sent==[row["mime"]]
    reload=AppTest.from_file("app.py")
    reload.query_params["run"]=[row["run"]]
    reload.run()
    assert not reload.exception
    assert sent==[row["mime"]]
    assert delivery.Ledger().latest(row["run"])["state"]=="accepted_by_gmail"


def test_stop_screening_blocks_followup_and_creates_no_review(tmp_path,monkeypatch):
    for module in (core,delivery,settings):
        monkeypatch.setattr(module,"RUNTIME",tmp_path)
    for key in ("OPIK_ENABLED","OPIK_WORKSPACE","OPIK_API_KEY"):
        monkeypatch.delenv(key,raising=False)
    request_started=Event()
    release_request=Event()
    calls=[]

    def provider_request(*args,**kwargs):
        calls.append(1)
        request_started.set()
        if not release_request.wait(10):
            raise AssertionError("The UI did not release the stubbed request.")
        return SimpleNamespace(status_code=200)

    def fake_run(question,scope,mode,recent,cap,web,model,trace,progress,*,query_plan=None):
        progress(workflow.Progress("retrieval","Fetching studies"))
        core.request(trace,"provider.request","GET","https://example.org")
        core.request(trace,"provider.followup","GET","https://example.org")

    monkeypatch.setattr(core.requests,"request",provider_request)
    monkeypatch.setattr(workflow,"run",fake_run)
    app=AppTest.from_file("app.py").run()
    app.text_input(key="research_question").set_value("Which synthetic studies qualify?").run()
    next(button for button in app.button if button.label=="Start screening").click().run()
    job=app.session_state["screening_job"]
    try:
        assert request_started.wait(5)
        app.button(key="stop_screening").click().run()
        assert job.stop.is_set() and not job.result.done()
        assert app.button(key="stop_screening").proto.disabled
    finally:
        release_request.set()
    assert isinstance(job.result.exception(timeout=5),core.ScreeningStopped)
    app.run()
    assert not app.exception and "run" not in app.query_params
    assert any("Screening stopped" in notice.value for notice in app.info)
    assert calls==[1] and delivery.Ledger().latest(job.id) is None


def test_pubmed_suggestion_is_editable_and_used_only_on_request(tmp_path,monkeypatch):
    from screener.providers import Model

    for module in (core,delivery,settings):
        monkeypatch.setattr(module,"RUNTIME",tmp_path)
    for key in ("OPIK_ENABLED","OPIK_WORKSPACE","OPIK_API_KEY"):
        monkeypatch.delenv(key,raising=False)
    planned=[]
    searched=[]
    def suggest(self,role,instructions,evidence,schema):
        planned.append(evidence)
        return PubMedPlan(intervention_terms=["metformin"],outcome_terms=["stroke","cardiovascular events"])
    def fake_run(question,scope,mode,recent,cap,web,model,trace,progress,*,query_plan=None):
        searched.append((question,scope,query_plan))
        return workflow.Report(question=question,scope=scope,date="2026-12-10",provider="Test",model="mock")
    monkeypatch.setattr(Model,"ask",suggest)
    monkeypatch.setattr(workflow,"run",fake_run)
    app=AppTest.from_file("app.py").run()
    question="What cardiovascular outcomes did metformin trials report?"
    app.text_input(key="research_question").set_value(question).run()
    assert all(b.label!="Enter PubMed terms manually" for b in app.button)
    app.button(key="suggest_pubmed").click().run()
    assert planned[0]["question"]==question and not searched
    assert not next(c for c in app.checkbox if c.label=="Use this query for PubMed").value
    app.text_input(key="research_question").set_value("Which metformin trials report stroke?").run()
    assert not any(c.label=="Use this query for PubMed" for c in app.checkbox)
    app.button(key="suggest_pubmed").click().run()
    assert len(planned)==2
    next(t for t in app.text_input if t.label=="Outcome search terms").set_value("stroke | myocardial infarction")
    next(c for c in app.checkbox if c.label=="Use this query for PubMed").check().run()
    assert any('"myocardial infarction"[tiab]' in code.value for code in app.code)
    next(b for b in app.button if b.label=="Start screening").click().run()
    if not app.query_params.get("run"):
        app.session_state["screening_job"].result.result(timeout=5)
        app.run()
    assert searched==[("Which metformin trials report stroke?",core.DEFAULT,
                      PubMedPlan(intervention_terms=["metformin"],outcome_terms=["stroke","myocardial infarction"]))]


def test_settings_require_operator_code_and_persist_masked_key(tmp_path,monkeypatch):
    monkeypatch.setattr(delivery,"RUNTIME",tmp_path)
    monkeypatch.setattr(settings,"RUNTIME",tmp_path)
    for key in settings.FIELDS:
        monkeypatch.delenv(key,raising=False)
    settings.save({"GEMINI_API_KEY":"saved-test-value"})
    app=AppTest.from_file("app.py").run()
    app.radio(key="app_page").set_value("Settings").run()
    assert not any(widget.label=="Groq API key" for widget in app.text_input)
    next(widget for widget in app.text_input if widget.label=="Operator access code").set_value(settings.operator_code())
    next(button for button in app.button if button.label=="Unlock operator access").click().run()
    assert {button.key.removeprefix("clear_") for button in app.button
            if button.key and button.key.startswith("clear_")}==settings.FIELDS
    assert not any(button.key=="reveal_GROQ_API_KEY" for button in app.button)
    app.button(key="reveal_GEMINI_API_KEY").click().run()
    assert app.text_input(key="setting_GEMINI_API_KEY").proto.placeholder=="saved-test-value"
    assert app.button(key="reveal_GEMINI_API_KEY").label=="Hide"
    app.button(key="reveal_GEMINI_API_KEY").click().run()
    assert app.text_input(key="setting_GEMINI_API_KEY").proto.placeholder=="*" * len("saved-test-value")
    app.button(key="clear_GEMINI_API_KEY").click().run()
    assert settings.configured("GEMINI_API_KEY")==""
    assert app.button(key="clear_GEMINI_API_KEY").proto.disabled
    next(widget for widget in app.text_input if widget.label=="Groq API key").set_value("mock-groq-key").run()
    next(widget for widget in app.text_input if widget.label=="Groq model ID").set_value("mock-model").run()
    next(widget for widget in app.text_input if widget.label=="Tavily API key").set_value("mock-tavily-key").run()
    assert not app.exception
    assert settings.configured("GROQ_API_KEY")=="mock-groq-key"
    assert settings.configured("GROQ_MODEL")=="mock-model"
    assert settings.configured("TAVILY_API_KEY")=="mock-tavily-key"
    assert sum(c.value=="✅ Configured" for c in app.caption)==3
    client=tmp_path/"client.json"
    client.write_text('{"installed":{}}',encoding="utf8")
    app.text_input(key="setting_GMAIL_OAUTH_CLIENT_FILE").set_value(str(client)).run()
    app.text_input(key="setting_GMAIL_TEST_RECIPIENT").set_value("reviewer@example.org").run()
    assert settings.configured("GMAIL_OAUTH_CLIENT_FILE")==str(client.resolve())
    assert settings.configured("GMAIL_TEST_RECIPIENT")=="reviewer@example.org"
    assert not any(button.label=="Approve and send via Gmail" for button in app.button)
    app=AppTest.from_file("app.py").run()
    app.radio(key="app_page").set_value("Settings").run()
    next(widget for widget in app.text_input if widget.label=="Operator access code").set_value(settings.operator_code())
    next(button for button in app.button if button.label=="Unlock operator access").click().run()
    field=next(widget for widget in app.text_input if widget.label=="Groq API key")
    assert field.value==""
    assert field.proto.placeholder=="*" * len("mock-groq-key")
    tavily=next(widget for widget in app.text_input if widget.label=="Tavily API key")
    assert tavily.value=="" and tavily.proto.placeholder=="*" * len("mock-tavily-key")
    oauth=app.text_input(key="setting_GMAIL_OAUTH_CLIENT_FILE")
    assert oauth.value=="" and oauth.proto.placeholder=="*" * len(str(client.resolve()))
    app.button(key="reveal_GMAIL_OAUTH_CLIENT_FILE").click().run()
    assert app.text_input(key="setting_GMAIL_OAUTH_CLIENT_FILE").proto.placeholder==str(client.resolve())
    app.button(key="reveal_GROQ_API_KEY").click().run()
    assert app.text_input(key="setting_GMAIL_OAUTH_CLIENT_FILE").proto.placeholder=="*" * len(str(client.resolve()))
    assert app.text_input(key="setting_GROQ_API_KEY").proto.placeholder=="mock-groq-key"
    app.radio(key="app_page").set_value("Screener").run()
    app.radio(key="app_page").set_value("Settings").run()
    assert app.text_input(key="setting_GROQ_API_KEY").proto.placeholder=="*" * len("mock-groq-key")
    assert sum(c.value=="✅ Configured" for c in app.caption)==5
    filename=next(widget for widget in app.text_input if widget.label=="Active dataset filename")
    assert filename.value=="synthetic_clinical_abstracts.json"
    assert any(c.value=="✅ Active dataset · 8 records" for c in app.caption)
    app.button(key="clear_GROQ_MODEL").click().run()
    assert settings.configured("GROQ_MODEL")==""
    assert settings.configured("GROQ_API_KEY")=="mock-groq-key"
    assert app.button(key="clear_GROQ_MODEL").proto.disabled
    app.button(key="clear_GMAIL_OAUTH_CLIENT_FILE").click().run()
    assert settings.configured("GMAIL_OAUTH_CLIENT_FILE")==""
    assert client.is_file() and settings.configured("GMAIL_TEST_RECIPIENT")=="reviewer@example.org"
    app.button(key="clear_LOCAL_DATASET").click().run()
    assert settings.configured("LOCAL_DATASET")=="" and app.button(key="clear_LOCAL_DATASET").proto.disabled
    next(button for button in app.button if button.label=="Restore bundled dataset").click().run()
    assert any(c.value=="✅ Active dataset · 8 records" for c in app.caption)
