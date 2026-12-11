import os
import hmac
import json
from collections import Counter
from pathlib import Path
from uuid import uuid4
import requests
import streamlit as st
from dotenv import load_dotenv
from pydantic import ValidationError

from screener.core import DEFAULT, ROOT, Failure, Scope, Trace
from screener.datasets import MAX_RECORDS, active_dataset, remove_dataset, replace_dataset, restore_dataset
from screener.delivery import Ledger, address, gmail_send, gmail_sender, message_html, message_sender, review_content
from screener.email_format import DECISIONS, ORIGINS, EmailContent
from screener.providers import Model
from screener.progress_ui import AgentProgress
from screener.query_plan import PubMedPlan, suggest_pubmed_plan
from screener.retrieval import pubmed_query, requested_publication_window
from screener.screening_job import ScreeningJob
from screener.settings import configured, is_local_request, operator_code, save
from screener.workflow import Report, draft, question_route, validate_scope_terms, validate_screening_question

load_dotenv(ROOT/".env")
DEMO = os.getenv("SCREENER_DEMO") == "1"
st.set_page_config(page_title="Clinical Literature Screener",page_icon="📖",layout="wide")
st.html(ROOT/".streamlit"/"theme.css")
ledger=Ledger()


@st.cache_data(ttl=45,show_spinner=False)
def installed_models(base):
    try:
        return [r["name"] for r in requests.get(base.rstrip("/")+"/api/tags",timeout=2).json()["models"]
                if not r["name"].endswith(":cloud")]
    except (requests.RequestException,ValueError,KeyError):
        return []


def reset():
    st.query_params.clear()
    st.session_state.clear()
    st.rerun()


def review_event(report,run_id,action,operation):
    trace=Trace(run_id,report.provider,report.model)
    try:
        with trace.span(action):
            result=operation()
            trace.emit(action+".result",str(result or "recorded"))
            return result
    finally:
        trace.finish()


def unlock_operator(context):
    if st.session_state.get("operator_settings"):
        return True
    code = operator_code()
    st.caption("Read runtime/settings-access.txt on the laptop to get the operator access code.")
    with st.form("unlock_"+context, clear_on_submit=True):
        supplied = st.text_input("Operator access code", type="password", placeholder=" ")
        if st.form_submit_button("Unlock operator access"):
            if code and hmac.compare_digest(supplied.strip().encode(), code.encode()):
                st.session_state["operator_settings"] = True
                st.rerun()
            st.error("Access code did not match.")
    return False


def setting_input(key, label, secret=False):
    field_key = "setting_"+key
    error_key = field_key+"_error"

    def save_field():
        if not st.session_state.get("operator_settings"):
            return
        value = st.session_state[field_key].strip()
        st.session_state.pop(error_key, None)
        if not value:
            return
        try:
            if key in {"GMAIL_TEST_RECIPIENT", "NCBI_EMAIL"}:
                value = address(value)
            elif key == "GMAIL_OAUTH_CLIENT_FILE":
                path = Path(value.strip('"')).expanduser().resolve()
                credentials = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(credentials, dict) or not isinstance(credentials.get("installed"), dict):
                    raise ValueError("Expected Desktop OAuth client JSON.")
                value = str(path)
            save({key:value})
            st.session_state[field_key] = ""
            hide_saved()
        except Failure as exc:
            st.session_state[error_key] = str(exc)
        except (ValueError, OSError):
            st.session_state[error_key] = "Check the path and format of the desktop OAuth client JSON."

    def clear_field():
        if not st.session_state.get("operator_settings"):
            return
        save({key:""})
        st.session_state[field_key] = ""
        st.session_state.pop(error_key, None)
        hide_saved()

    def hide_saved():
        if st.session_state.get("revealed_setting")==key:
            st.session_state.pop("revealed_setting",None)

    current = configured(key)
    revealed = secret and st.session_state.get("revealed_setting")==key
    if secret and current.strip():
        field, visibility, clear = st.columns([5, 1.25, 1], vertical_alignment="bottom")
        if visibility.button("Hide" if revealed else "Show",key="reveal_"+key,
                             icon=":material/visibility_off:" if revealed else ":material/visibility:",
                             help=f"{'Hide' if revealed else 'Show'} the saved {label}."):
            if revealed:
                hide_saved()
            else:
                st.session_state["revealed_setting"]=key
            st.rerun()
    else:
        field, clear = st.columns([5, 1], vertical_alignment="bottom")
    placeholder = current
    if secret and not revealed:
        placeholder = "*" * len(current)
    field.text_input(label, key=field_key, type="password" if secret else "default",
                     placeholder=placeholder or (" " if secret else None),
                     on_change=save_field)
    clear.button("Clear", key="clear_"+key, help=f"Clear {label}.",
                 disabled=not (current.strip() or st.session_state.get(field_key,"").strip()),
                 on_click=clear_field)
    if error := st.session_state.get(error_key):
        st.error(error)
    if current.strip():
        st.caption("✅ Configured")


def settings_page():
    st.title("Provider settings")
    if not unlock_operator("settings"):
        return
    if st.button("Lock settings"):
        st.session_state.pop("operator_settings", None)
        st.session_state.pop("revealed_setting", None)
        st.rerun()
    st.caption("Press Enter after changing a field to save it. Use Show to see a saved value.")
    for provider in ("Gemini", "Groq"):
        st.subheader(provider)
        prefix = provider.upper()
        setting_input(prefix+"_API_KEY", provider+" API key", secret=True)
        setting_input(prefix+"_MODEL", provider+" model ID")
    st.subheader("Gmail")
    st.caption("The default recipient prefills To in Screener. Choose the sender during Google OAuth sign-in.")
    setting_input("GMAIL_TEST_RECIPIENT","Default recipient email")
    setting_input("GMAIL_OAUTH_CLIENT_FILE","Desktop OAuth client JSON path on this laptop",secret=True)
    st.caption("After saving the OAuth client path, run this command from the project folder to connect a Gmail account.")
    st.code(r".\.venv\Scripts\python.exe -m screener.delivery",language="powershell")
    st.subheader("PubMed")
    st.caption("PubMed E-utilities supports low-volume searches without an API key.")
    setting_input("NCBI_API_KEY", "NCBI API key", secret=True)
    setting_input("NCBI_EMAIL", "NCBI contact email")
    st.subheader("Web search")
    setting_input("TAVILY_API_KEY", "Tavily API key", secret=True)
    st.subheader("Opik")
    setting_input("OPIK_WORKSPACE", "Opik workspace")
    setting_input("OPIK_API_KEY", "Opik API key", secret=True)
    dataset_settings()


def dataset_settings():
    st.divider()
    st.subheader("Local dataset")
    if message := st.session_state.pop("dataset_notice", None):
        st.success(message)
    try:
        name, dataset = active_dataset()
    except (Failure, OSError):
        name, dataset = None, None
        st.warning("The active local dataset could not be read. Upload a valid replacement.")
    filename, clear = st.columns([5, 1], vertical_alignment="bottom")
    filename.text_input("Active dataset filename", value=name or "", disabled=True)
    if clear.button("Clear",key="clear_LOCAL_DATASET",help="Remove the active dataset from new searches.",
                    disabled=dataset is None):
        remove_dataset()
        st.session_state["dataset_notice"]="Removed the active dataset from new searches."
        st.rerun()
    if dataset:
        st.caption(f"✅ Active dataset · {len(dataset.records)} records")
    else:
        st.info("No local dataset is active. Public searches are still available.")

    with st.form("local_dataset",clear_on_submit=True):
        upload=st.file_uploader("Dataset JSON",type=["json"],
                                help=f"Use the supplied format with 1–{MAX_RECORDS} records and a 2 MB limit.")
        if st.form_submit_button("Use uploaded dataset"):
            if upload is None:
                st.warning("Choose a JSON file to upload.")
            else:
                try:
                    _, uploaded=replace_dataset(upload.name,upload.getvalue())
                except (Failure,OSError) as exc:
                    st.error(str(exc) if isinstance(exc,Failure) else "The dataset could not be saved.")
                else:
                    st.session_state["dataset_notice"]=f"Saved the active dataset with {len(uploaded.records)} records."
                    st.rerun()
    if st.button("Restore bundled dataset"):
        try:
            restore_dataset()
        except (Failure,OSError):
            st.error("The bundled dataset could not be restored.")
        else:
            st.session_state["dataset_notice"]="Restored the bundled dataset."
            st.rerun()


@st.fragment(run_every=0.3)
def screening_progress(job):
    if job.result.done():
        st.session_state.pop("screening_job",None)
        if job.stop.is_set():
            st.session_state["screening_notice"]=("info","Screening stopped. No email review was created.")
        else:
            try:
                report=job.result.result()
                sender="" if DEMO else gmail_sender()
                recipient="" if DEMO else configured("GMAIL_TEST_RECIPIENT").strip() or sender
                ledger.put(job.id,recipient,
                           "Clinical literature screening report",report.plain(),report,sender=sender)
            except Exception as exc:
                detail=str(exc) if isinstance(exc,Failure) else f"Run could not complete ({type(exc).__name__})."
                st.session_state["screening_notice"]=("error",f"{detail} Run ID {job.id}.")
            else:
                st.query_params["run"]=job.id
        st.rerun()

    with st.container(border=True):
        st.button("Stop screening",key="stop_screening",disabled=job.stop.is_set(),on_click=job.stop.set)
        if job.stop.is_set():
            st.info("Stopping screening. Waiting for the active step to finish.")
        while not job.pending.empty():
            job.events.append(job.pending.get())
        progress=AgentProgress()
        for event in job.events:
            progress.update(event,render=False)
        progress.render()


def pubmed_suggestion(question,scope,recent,provider,model_name,*,enabled):
    context=(question,scope.model_dump_json())
    suggestion=st.session_state.get("pubmed_suggestion")
    if suggestion and (suggestion["context"]!=context or suggestion["plan"] is None):
        st.session_state.pop("pubmed_suggestion",None)
        suggestion=None
    if st.button("Suggest PubMed query",disabled=not enabled,key="suggest_pubmed"):
        trace=Trace(uuid4().hex,provider,model_name)
        try:
            with st.spinner("Finding alternative PubMed search terms…"),trace.span("retrieval.query_planning"):
                plan=suggest_pubmed_plan(question,scope,Model(provider,model_name,trace))
            suggestion={"context":context,"id":trace.run_id,"plan":plan}
            st.session_state["pubmed_suggestion"]=suggestion
        except Failure as exc:
            st.error(str(exc))
        finally:
            trace.finish()
    if not suggestion:
        return None,True

    plan_id=suggestion["id"]
    plan=suggestion["plan"]
    with st.expander("Review suggested PubMed query",expanded=True):
        st.caption("Separate alternatives with |. Population comes from Research scope. Europe PMC uses the same terms if it runs.")
        intervention=st.text_input("Intervention search terms",value=" | ".join(plan.intervention_terms),
                                   max_chars=520,key=f"pubmed_intervention_{plan_id}")
        outcome=st.text_input("Outcome search terms",value=" | ".join(plan.outcome_terms),
                              max_chars=520,key=f"pubmed_outcome_{plan_id}")
        use=st.checkbox("Use this query for PubMed",key=f"pubmed_use_{plan_id}")
        try:
            edited=PubMedPlan(intervention_terms=intervention.split("|"),outcome_terms=outcome.split("|"))
        except ValidationError:
            st.warning("Enter 1–6 plain terms per box, separated by |. Each term must be 2–80 characters.")
            return None,not use
        st.code(pubmed_query(scope,recent,plan=edited),language=None,wrap_lines=True)
        return edited if use else None,True


def builder():
    st.title("Clinical literature screener")
    st.write("Screen studies against a research question, inspect the cited evidence, and review the report before delivery.")
    if DEMO:
        st.caption("Public demo. Use the sample dataset or search public literature. Email delivery is disabled.")
    with st.sidebar:
        st.header("Run settings")
        providers=["Ollama"]+[p for p in ("Gemini","Groq") if configured(p.upper()+"_API_KEY")]
        provider=st.selectbox("Model provider",providers)
        if provider=="Ollama":
            preferred=os.getenv("OLLAMA_MODEL","qwen3:4b-instruct")
            models=installed_models(os.getenv("OLLAMA_URL","http://127.0.0.1:11434"))
            choices=list(dict.fromkeys([preferred,*models]))
            selected=preferred if preferred in models or not models else ("qwen3.5:4b" if "qwen3.5:4b" in models else models[0])
            model_name=st.selectbox("Local model",choices,index=choices.index(selected))
            if not models:
                st.caption("Ollama has not reported any installed models. Start Ollama and install the selected model.")
        else:
            model_name=st.text_input("Cloud model ID",value=configured(provider.upper()+"_MODEL"),key="model_id_"+provider).strip()
            st.caption("The selected cloud provider receives the question and supporting evidence.")
        st.divider()
        with st.container(horizontal=True,vertical_alignment="center",gap="small"):
            additional_web_search=st.toggle("Web search",key="additional_web_search",
                                            disabled=st.session_state.get("pubmed_only",False))
            with st.popover("?",type="tertiary",help="About web search",key="web_search_info"):
                st.write("When eligible abstracts have too little information about the outcome, search Europe PMC and then Tavily within the shared limit. Turn on Web search to include Tavily even when there is enough evidence.")

    question=st.text_input("Research question",key="research_question",max_chars=1200,
                           placeholder="Which synthetic studies qualify under the screening rules?")
    inferred_mode,inferred_recent=question_route(question)
    source_labels={"Auto":"Automatic","Synthetic":"Local dataset","Public":"Public literature","Both":"Both sources"}
    filters=st.container(border=True,key="search_filters")
    filters.subheader("Search filters")
    source_col,limit_col=filters.columns([1.45,1])
    source=source_col.radio("Sources",list(source_labels),horizontal=True,format_func=source_labels.__getitem__,
                            key="search_sources")
    mode=inferred_mode if source=="Auto" else source
    pubmed_only=limit_col.toggle("PubMed only",key="pubmed_only",
                                help="Use PubMed for public results. With Automatic or Both sources, also search the local dataset.")
    if pubmed_only:
        mode={"Auto":"BothPubMed","Both":"BothPubMed","Public":"PubMedOnly","Synthetic":"Synthetic"}[source]
    mode_labels={**source_labels,"PubMedOnly":"PubMed only","BothPubMed":"Local dataset and PubMed"}
    cap=limit_col.slider("Maximum public records",1,100,50,disabled=mode=="Synthetic",key="pubmed_cap",
                       help="In PubMed-only mode the entire limit goes to PubMed. Otherwise it is shared across public sources.")
    recent=mode!="Synthetic" and inferred_recent
    scope=DEFAULT
    scope_panel=filters.container(key="scope_control")
    with scope_panel.container(key="scope_switch",horizontal=True,vertical_alignment="center",gap="small"):
        custom_scope=st.toggle("Customize",value=True,key="custom_scope")
        with st.popover("?",type="tertiary",help="About research scope",key="scope_info"):
            st.write("Edit the population, intervention, and outcome. Turn Customize off to use the assessment defaults.")
    with scope_panel.expander("Research scope"):
        a,b,c=st.columns(3)
        values=[a.text_input("Population",DEFAULT.population,max_chars=200,disabled=not custom_scope).strip(),
                b.text_input("Intervention",DEFAULT.treatment,max_chars=150,disabled=not custom_scope).strip(),
                c.text_input("Outcome",DEFAULT.outcome,max_chars=200,disabled=not custom_scope).strip()]
        ready=not custom_scope or all(len(value)>=3 for value in values)
        if not custom_scope:
            st.caption("Using assessment defaults: adults with type 2 diabetes, metformin, and clinical cardiovascular events.")
        elif ready:
            scope=Scope(population=values[0],treatment=values[1],outcome=values[2])
        else:
            st.info("Specify the population, intervention, and outcome to resolve the scope before searching.")
    question_ready=False
    window=None
    if ready and question.strip():
        try:
            validate_screening_question(question,scope)
            validate_scope_terms(scope)
            if mode!="Synthetic":
                window=requested_publication_window(question)
        except Failure as exc:
            st.info(str(exc))
        else:
            question_ready=True
            if mode!="Synthetic":
                date_label=(f"{window[0]:%d %b %Y} to {window[1]:%d %b %Y}" if window else
                            "Last five years" if recent else "From 2015")
                st.caption(f"Searching {mode_labels[mode]} · {date_label}")
            elif source=="Auto":
                st.caption("Searching "+source_labels[mode])
    if notice:=st.session_state.pop("screening_notice",None):
        level,message=notice
        (st.error if level=="error" else st.info)(message)
    job=st.session_state.get("screening_job")
    query_plan,plan_ready=None,True
    if mode!="Synthetic":
        query_plan,plan_ready=pubmed_suggestion(question,scope,window or recent,provider,model_name,
                                               enabled=bool(question_ready and model_name and not job))
    else:
        st.session_state.pop("pubmed_suggestion",None)
    if st.button("Start screening",type="primary",disabled=bool(job) or not(question_ready and model_name and plan_ready)):
        st.session_state["screening_job"]=ScreeningJob(question,scope,mode,recent,cap,
                                                     additional_web_search,provider,model_name,query_plan)
        st.rerun()
    if job:
        screening_progress(job)


RULE_LABELS={"human":"human participants","randomized":"randomized design","population":"population",
             "treatment":"intervention","outcome":"outcome","total":"sample size","year":"publication year"}
DECISION_SECTIONS={
    "Include":("Included studies","These were human randomized trials published from 2015 onward, with more than 50 participants and a matching population, intervention, and outcome."),
    "Exclude":("Excluded studies","These studies clearly failed at least one eligibility rule."),
    "Needs review":("Studies needing review","A required detail was missing or unclear, and no definite exclusion applied."),
    "Screening incomplete":("Incomplete screening","The screening step could not verify these decisions."),
}


def show_evidence(report):
    origins=list(report.summaries)
    for tab,origin in zip(st.tabs(origins),origins):
        with tab:
            rows=[d for d in report.rows if d.record.origin==origin]
            with st.expander("Candidate checks"):
                if origin=="Public" and (budget_note:=report.public_budget_note):
                    st.caption(budget_note)
                for source in report.sources:
                    if (source.name=="Local RAG")==(origin=="Synthetic"):
                        st.caption(source.name+" · "+source.status+" · "+source.note)
            summary=report.summaries[origin]
            takeaway,ids=report.overall_takeaway(origin)
            st.subheader("Overall summary")
            st.text(takeaway+(f" [{', '.join(ids)}]" if ids else ""))
            if origin=="Public":
                st.markdown(f"**{report.public_search_date_note}**")
            evidence=report.evidence_table(origin)
            for verdict,(heading,description) in DECISION_SECTIONS.items():
                group=[row for row in rows if row.verdict==verdict]
                if verdict=="Screening incomplete" and not group:
                    continue
                st.subheader(heading)
                if not group:
                    st.write("No studies in this group.")
                    continue
                st.write(description)
                if verdict in {"Exclude","Needs review"}:
                    state="fail" if verdict=="Exclude" else "unknown"
                    counts=Counter(RULE_LABELS.get(key,key) for row in group for key,fact in row.facts.items()
                                   if fact.state==state)
                    if counts:
                        label="Rules failed" if verdict=="Exclude" else "Details to verify"
                        st.caption(label+" · "+", ".join(f"{rule} ({count})" for rule,count in counts.most_common()))
                citation=st.column_config.LinkColumn("Source",display_text="Open source") if origin=="Public" else None
                label=f"Show {len(group)} {'study' if len(group)==1 else 'studies'}"
                with st.expander(label):
                    if verdict=="Exclude":
                        st.dataframe(report.exclusions(origin),hide_index=True,width="stretch",column_config={
                            "Year":None,"Citation":citation},
                            column_order=("ID","Study","Publication date","Failed rule","Source excerpt","Citation"))
                        continue
                    st.dataframe([item for item in evidence if item["Decision"]==verdict],hide_index=True,width="stretch",
                                 column_config={"Year":None,"Citation":citation})
                    records={row.record.id:row for row in group}
                    selected=st.selectbox("Study details",list(records),index=None,key=f"study_{origin}_{verdict}",
                                          format_func=lambda rid, group=records: f"{rid} · {group[rid].record.title}")
                    if selected is None:
                        continue
                    d=records[selected]
                    r=d.record
                    if verdict!="Include":
                        for fact in d.facts.values():
                            if fact.state=="unknown" and fact.reason:
                                st.text(fact.reason)
                    st.caption(f"{r.via} | Published {r.publication_label} | Reported total: {d.total or 'Unreported'}")
                    if r.origin=="Public":
                        st.link_button("Open source record",r.url)
                    for claim in summary.claims:
                        if claim.record_id==selected:
                            st.text(claim.statement)
                    st.dataframe([{"Rule":key,"Result":f.state,"Reason":f.reason,"Source excerpt":f.quote}
                                  for key,f in d.facts.items()],hide_index=True,width="stretch")
                    st.text(r.abstract or "Abstract unavailable.")


def email_content_editor(report, review_id, saved):
    with st.expander("Choose what goes in the email"):
        sources, decisions, other=st.columns(3)
        sources.markdown("**Evidence sources**")
        origins=tuple(origin for origin in ORIGINS if (
            sources.checkbox(f"{origin} evidence",value=origin in saved.origins,key=f"mail_{origin}_{review_id}")
            if origin in report.summaries else origin in saved.origins
        ))
        decisions.markdown("**Screening decisions**")
        verdicts=tuple(verdict for verdict in DECISIONS if decisions.checkbox(
            verdict,value=verdict in saved.decisions,key=f"mail_{verdict}_{review_id}"))
        other.markdown("**Report sections**")
        summary=other.checkbox("Summary",value=saved.summary,key=f"mail_summary_{review_id}",
                               help="Include the cited findings from eligible studies in the selected sources.")
        coverage=other.checkbox("Search coverage",value=saved.coverage,key=f"mail_coverage_{review_id}")
    return EmailContent(origins=origins,decisions=verdicts,summary=summary,coverage=coverage)


def display(run_id,row):
    report=Report.model_validate_json(row["report"])
    try:
        validate_screening_question(report.question,report.scope)
    except Failure as exc:
        st.title("Screening needs a new question")
        st.write(report.question)
        st.warning(str(exc))
        if st.button("New screening"):
            reset()
        return
    with st.sidebar:
        st.header("Run details")
        st.write(report.provider+" · "+report.model)
        st.caption(report.date+" · Version "+str(row["version"]))
        if st.button("New screening"):
            reset()
        st.download_button("Download cited report",report.plain(),file_name="clinical-evidence.txt")
        st.download_button("Download source records",report.model_dump_json(indent=2),file_name="screening.json")
    st.title("Evidence review")
    st.write(report.question)
    labels=["Include","Exclude","Needs review"]
    if any(d.verdict=="Screening incomplete" for d in report.rows):
        labels.append("Screening incomplete")
    metrics=st.columns(len(labels))
    for col,label in zip(metrics,labels):
        col.metric(label,sum(d.verdict==label for d in report.rows),border=True)
    if report.problems:
        st.error("Email approval is blocked.")
        with st.expander("Critic feedback and screening issues"):
            for issue in report.problems:
                st.text(issue.strip())
    show_evidence(report)
    if report.history:
        with st.expander("Critic revision history"):
            for event in report.history:
                st.text(event)
    if DEMO:
        st.divider()
        st.header("Report preview")
        st.caption("Email delivery is disabled in the public demo.")
        if formatted_body:=message_html(row["mime"]):
            st.html(formatted_body)
        return
    st.divider()
    st.header("Email review")
    st.caption(f"Version {row['version']} · {row['state']} · SHA-256 {row['digest']}")
    preview_sender=message_sender(row["mime"])
    formatted_body=message_html(row["mime"])
    st.text("From: "+(preview_sender or "Gmail account not configured")+"\nTo: "+
            (row["recipient"] or "Recipient not configured")+"\nSubject: "+row["subject"])
    with st.expander("Read exact email body", expanded=row["state"] in ("ready","failed")):
        if formatted_body:
            st.html(formatted_body)
        else:
            st.code(row["body"],language=None,wrap_lines=True)
    current=row["state"]
    if current in {"unknown","in_flight"}:
        st.warning("Delivery is unresolved. Check Gmail Sent or confirm receipt with the recipient. Replay is blocked.")
    if current=="accepted_by_gmail":
        st.success("Accepted by Gmail. Confirm arrival with the recipient.")
    if current=="delivered_verified":
        st.success("Receipt confirmed in the recipient inbox.")
    if current=="failed":
        st.error(row["provider_id"])
    if current not in {"ready","failed"}:
        return
    sender=gmail_sender()
    recipient=row["recipient"]
    can_edit=is_local_request(st.context.headers) or bool(st.session_state.get("operator_settings"))
    if not can_edit:
        st.caption("Open the local app or unlock operator access in Settings to review and send email.")
        return
    can_send=bool(sender and recipient and preview_sender==sender)
    if not sender:
        st.info("Connect a Gmail sender with the desktop OAuth setup before preparing an email.")
    if sender and preview_sender!=sender:
        st.info("Update the email preview to use the currently configured Gmail sender.")
    try:
        to_col, subject_col=st.columns([1, 1.45])
        new_recipient=to_col.text_input("To",value=recipient or sender,max_chars=254,key="to_"+row["id"]).strip()
        new_subject=subject_col.text_input("Subject",value=row["subject"],max_chars=180,key="subject_"+row["id"]).strip()
        saved_content=review_content(row)
        content=email_content_editor(report,row["id"],saved_content)
        edited=(new_recipient,new_subject,sender,content)!=(recipient,row["subject"],preview_sender,saved_content)
        upgrade=formatted_body is None
        can_send=can_send and not edited
        if edited:
            st.caption("Update the email preview before approving your changes.")
        label="Format email preview" if upgrade and not edited else "Update email preview"
        if st.button(label,disabled=not((edited or upgrade) and new_subject),key="update_"+row["id"]):
            review_event(report,run_id,"human.update_email_preview",
                         lambda:ledger.update_envelope(row["id"],new_recipient,new_subject,sender,
                                                       format_report=upgrade,content=content))
            st.rerun()
        a,b=st.columns(2)
        if a.button("Approve and send via Gmail",type="primary",disabled=not can_send,key="send_"+row["id"]):
            review_event(report,run_id,"gmail.send",
                         lambda:ledger.approve(row["id"],row["digest"],recipient,gmail_send,sender=sender))
            st.rerun()
        if b.button("Reject this version",key="reject_"+row["id"]):
            review_event(report,run_id,"human.reject",lambda:ledger.transition(row["id"],{"ready","failed"},"rejected"))
            st.rerun()
        if ledger.can_revise(run_id):
            with st.expander("Request changes"):
                changes=st.text_area("Requested changes",max_chars=1000)
                st.caption("The next version requires a fresh Critic check and approval.")
                if st.button("Prepare revised version",disabled=edited or not changes.strip()):
                    ledger.transition(row["id"],{"ready","failed"},"revising")
                    trace=Trace(run_id,report.provider,report.model)
                    try:
                        with st.status("Preparing revision",expanded=True),trace.span("human.revision"):
                            progress=AgentProgress()
                            revised=draft(report,Model(report.provider,report.model,trace),trace,changes,progress.update)
                            ledger.put(run_id,recipient,row["subject"],revised.plain(),revised,row["id"],sender=preview_sender)
                            progress.finish(revised.cleared)
                    except Exception:
                        ledger.transition(row["id"],{"revising"},"revision_failed")
                        raise
                    finally:
                        trace.finish()
                    st.rerun()
    except Failure as exc:
        st.error(str(exc))


rid=st.query_params.get("run","")
if not DEMO and st.sidebar.radio("Page",["Screener","Settings"],key="app_page",
                                disabled=bool(st.session_state.get("screening_job")))=="Settings":
    with st.container(key="settings_page"):
        settings_page()
else:
    st.session_state.pop("revealed_setting",None)
    with st.container(key="screener_page"):
        if rid:
            row=ledger.latest(rid) if len(rid)==32 else None
            if row:
                display(rid,row)
            else:
                st.warning("This report link is unavailable.")
                if st.button("Start a new screening"):
                    reset()
        else:
            builder()
