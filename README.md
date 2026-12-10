# Clinical Trial Literature Screener

A laptop-hosted Streamlit application for protocol-based literature screening. It retrieves PubMed records and local abstracts, shows cited screening decisions, drafts a synthesis, and checks the report before human approval and Gmail delivery. The supplied synthetic abstracts are fictional training fixtures.

## Setup on Windows

Use Python 3.12 or later. The current laptop was tested with Python 3.14 and the installed Ollama model `qwen3.5:4b`.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
.\start.ps1
```

Open [the local Streamlit app](http://localhost:8501). Ollama must be running for local inference. The default configuration names `qwen3:4b-instruct`. If it is absent, the picker prefers the installed `qwen3.5:4b` and lists other installed local models. Set `GEMINI_API_KEY` and `GEMINI_MODEL`, or `GROQ_API_KEY` and `GROQ_MODEL`, in the local `.env` to enable the corresponding provider. Each run uses the selected provider throughout. Cloud inference transmits the question and relevant study evidence to the selected provider.

To share during the walkthrough, install Cloudflare's `cloudflared`, put it on PATH, and run `.\start.ps1 -Share`. Read the temporary address from `runtime/tunnel.log`. Keep the laptop, Streamlit, and tunnel online. Share the URL only with the reviewer. Email approval controls require a local session or operator access.

For a public demo, run a separate clean checkout with `SCREENER_DEMO=1` on a different port. This mode exposes the screener and report preview, uses local Ollama and the bundled sample dataset, and disables provider settings, Gmail delivery, and remote tracing. Keep any live operator reports and credentials in the private checkout.

For Streamlit Community Cloud, deploy `streamlit_demo.py` from this repository. The hosted app opens a verified synthetic sample without a model credential. To enable live screening, set either `SCREENER_HOSTED_GEMINI_API_KEY` and `SCREENER_HOSTED_GEMINI_MODEL`, or `SCREENER_HOSTED_GROQ_API_KEY` and `SCREENER_HOSTED_GROQ_MODEL` in the hosted app's Secrets. The hosted app keeps Gmail delivery, remote tracing, and operator settings disabled.

## Architecture

Open **Settings → Local dataset** to upload or replace the active JSON, remove it from new runs, or restore the bundled dataset. Uploads use the bundled schema and accept up to 40 unique records and 2 MB per file. Saved reports retain the source text used in their original runs.

Set **Maximum public records** in **Search filters**. The default of 50 is shared across PubMed, Europe PMC, and Tavily. The local synthetic dataset is screened separately. During screening, **Stop screening** prevents further retrieval and model calls once the current call returns or times out. A stopped run has no email review.

Ask a clinical trial question. For topics outside the assessment’s metformin and cardiovascular scope, enter the population, intervention, and outcome under **Research scope**. PubMed and Europe PMC use population, intervention, and outcome search terms. A search for type 2 diabetes also accepts the broader term “diabetes” to retrieve abstracts that omit the subtype. The Eligibility Agent checks the exact population against the cited text.

For a public search, **Suggest PubMed query** uses the selected model to propose editable terms. Keep one concept per **Research scope** field and use `|` for alternatives in the editor. Select **Use this query for PubMed** to use the displayed query. Europe PMC retains the same alternative groups when it runs as a fallback. A changed question or scope clears the editor.

| Stage | Behaviour |
| --- | --- |
| Retrieval | PubMed ESearch requests the randomized controlled trial publication type and date window and receives the first 70% of the shared budget. With a limit of 50, the normal allocation is 35 PubMed, 10 Europe PMC, and up to 5 Tavily. When there is room left, the next source runs if fewer than two eligible abstracts report a comparison for the requested outcome or no eligible abstract reports a numerical comparison. This routing check leaves screening decisions unchanged. Unused candidate slots can pass to later sources, with up to 10 Tavily results per run. Turn on **Web search** to run Tavily with remaining capacity even when the earlier sources supplied enough evidence. The limit counts candidates before deduplication and screening. Records are deduplicated by PMID, DOI, or URL. |
| Local retrieval | TF-IDF ranks all eight assessment records by relevance so the demonstration also covers every exclusion and needs-review case. |
| Eligibility | The agent extracts facts from cited source sentences. The Python coordinator applies the screening rules to each record. |
| Synthesis and critique | The source sections are kept distinct. Only included findings enter the synthesis. Sentence IDs resolve to verbatim excerpts. Code checks citations and numeric support. The model checks semantic and interpretive errors. A failed Critic check allows one targeted revision per round and blocks approval if issues persist. |
| Human review | Inspect the recipient, subject, full report and version digest in Streamlit. Approve, reject, or request one revised version. Any revision requires fresh approval. |
| Delivery | SQLite records the approved digest and claims the exact stored MIME bytes in one transaction. Replays and unknown delivery outcomes remain blocked. Gmail API acceptance and inbox receipt are recorded separately. |
| Observability | Local JSONL records stage durations, attempts, token counts when available, model identity and delivery state. Add your Opik workspace and API key in Settings to send sanitized spans to Opik. |

## Screening rules

The demonstration applies the assignment rules to metformin and clinical cardiovascular outcomes in adults with type 2 diabetes.

- **Include** human randomised trials published from 2015 onward with a reported total greater than 50 and a matching population, intervention, and outcome.
- **Exclude** records with any definite failed criterion. Cite the reason even if other criteria are unclear.
- **Needs review** applies when a required detail is missing or unclear and every known criterion passes. Only included studies enter their source-specific synthesis.

## Design rationale

A Python coordinator makes the retrieval fallbacks, bounded Critic revision, and approval transitions explicit and independently testable. The model extracts and critiques evidence while code enforces eligibility thresholds and checks citations. TF-IDF ranks the small local corpus while allowing every assessment fixture to be screened. SQLite records approval and claims an email in one transaction so concurrent approvals cannot dispatch an identical report twice.

## Limitations

- PubMed indexing, retrieval caps, and inaccessible publisher pages can limit coverage. The report shows the available records and identifies capped or unavailable sources.
- Screening relies on available abstracts. Missing information can require full-text review, and the Critic can miss interpretive omissions such as an overall estimate displaced by subgroup results.
- The custom scope captures population, intervention, and outcome. The question can describe a comparator, but the app has no independent comparator field or filter.

## Improvement after testing

The original five-year metformin run screened three of 837 broad PubMed matches. After adding the randomised trial publication-type filter, checking type and year before eligibility, and raising the default cap to 50, a repeat run screened 50 of 59 indexed PubMed candidates. The repeat found zero confirmed eligible records under the assessment rules. [Evaluation results and run IDs](docs/EVALUATION.md#failure-investigated)

An aspirin run exposed a population term missing from the reviewed query and a cardiovascular outcome narrowed to myocardial infarction. The corrected live query preserved diabetes and cardiovascular composites. It retrieved ASCEND in the first eight PubMed results. The abstract supported aspirin versus placebo and the cardiovascular endpoint. It left the type 2–specific result unconfirmed, so the study remained in Needs review with the population reason. [Aspirin regression and run IDs](docs/EVALUATION.md#aspirin-search-regression)

## Gmail setup

Use **Settings** in the Streamlit sidebar for Gemini, Groq, PubMed, and Tavily. Press Enter after changing a field to save it. Open `runtime/settings-access.txt` locally to get the operator access code. Keep that code private when sharing the assessor link. Saved settings take precedence over matching `.env` values. The PubMed API key is optional.

1. Enable Gmail API in your Google Cloud project, register a desktop OAuth client, and add your own Gmail account as a test user if the application is in testing.
2. In **Settings → Gmail**, enter the downloaded **Desktop OAuth client JSON path on this laptop**. Optionally set **Default recipient email** to prefill **To** for the assessment self-send. The equivalent `.env` fields are `GMAIL_OAUTH_CLIENT_FILE` and `GMAIL_TEST_RECIPIENT`. The token defaults to `~/.clinical-screener/gmail-token.json`. Keep both files outside version control.
3. Run `.\.venv\Scripts\python.exe -m screener.delivery` locally and consent using the Gmail account you want to send from. OAuth grants `gmail.send` and confirms the account’s email address. Re-run this setup when switching senders or upgrading an existing token.
4. In **Email review**, enter any valid recipient in **To** and edit **Subject** if needed. Under **Choose what goes in the email**, select the evidence sources, screening decisions, summary, and search coverage. Click **Update email preview** to see the exact email. Any change to the sender, recipient, subject, or selected content requires fresh approval. On a shared link, email controls require operator access.
5. Click **Approve and send via Gmail** after reviewing the exact displayed message. Confirm receipt and run `.\.venv\Scripts\python.exe -m screener.reconcile RUN_ID` to record it.

## Verification

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m screener.verify --source Both --model qwen3.5:4b --limit 50 --web
```

The verification command writes cited reports in `runtime/reports` and trace metadata in `runtime/traces`. Approval, rejection, and duplicate prevention can be checked with the mock transport in the test suite. The live Gmail send requires your OAuth consent and explicit approval of a specific report. [Evaluation and walkthrough](docs/EVALUATION.md)

After connecting Opik, use `.\.venv\Scripts\python.exe -m screener.export_traces RUN_ID [RUN_ID ...]` to replay the stages and original timings of saved local runs. The command reads the spans back from Opik and writes the redacted exports to `runtime/opik`.

OpenAI Codex assisted with implementation, tests, and documentation.

