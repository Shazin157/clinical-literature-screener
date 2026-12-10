# Evaluation and walkthrough

Run references identify local evidence in `runtime/reports` and `runtime/traces`. Inbox confirmation and remote trace capture have separate completion criteria.

## Scenarios

| Scenario | Expected behaviour | Actual result | Lesson learned |
| --- | --- | --- | --- |
| Normal live and synthetic verification | Save the live query and counts, cite screening decisions, and keep real and synthetic evidence distinct. | The live run `2dbc3c33745a4ac2811092e210baba0e` and synthetic run `4dcec28c41074ac5bd487408a4a7f675` each cleared. The synthetic run had three includes, four exclusions, and one needs-review record. The live run screened 100 records and had no confirmed includes. | A retrieved trial can fail the study comparison rule. Keep synthetic findings separate from the real evidence gap. |
| Ambiguous or out-of-scope question | Ask for a clinical trial question or a matching population, intervention, and outcome before retrieval. | The UI disabled screening for “What is cancer?” and showed guidance. The workflow rejected it before retrieval. An unrelated lung screening question required a custom scope. | Validate the question against the scope before dispatching a search. |
| Eligibility boundaries and missing details | Screen otherwise eligible trials at the year and sample boundaries. Include 2015 with 51 participants. Exclude 2014 and samples of 50. Flag missing required fields for review when no definite exclusion applies. | The boundary check included the 2015 record with 51 participants and excluded the 2014 record and the 50-participant record. In the supplied fixtures, SYN003 required review for an unreported total and SYN005 was excluded as an animal study. | Apply the date and size thresholds consistently and give a definite exclusion priority over a missing field. |
| Weak or contradictory draft | Detect unsupported claims and discard Critic objections lacking matching excerpts. | The test suite detected an invented quote, rejected unsupported objections, and kept a source-backed statement that no confidence interval or p value was reported. The live synthetic run `4dcec28c41074ac5bd487408a4a7f675` cleared with SYN001, SYN002, and SYN008 included. | Ground Critic feedback in both the disputed text and source excerpt. |
| Critic revision limit | Inject a conflict that persists after one automated repair. | The automated test observed two Critic checks and a blocked report. | Surface the unresolved concern and disable approval. |
| No results | Return successful empty responses from the live source adapters. | The mocked run returned empty PubMed, Europe PMC, and Tavily results and disclosed the lack of eligible records. | A successful empty response is observable separately from provider failure. |
| Shared public search limit | At a limit of 50, start with 35 PubMed candidates and allow up to 10 Europe PMC and 5 Tavily candidates if the earlier searches find fewer than two eligible studies. Keep the overall checked count at or below 50. | Mocked runs confirmed the 35/10/5 allocation, carryover when a source returned fewer candidates, a stop after two eligible studies, and no fallback when a one-candidate budget was spent. | Count candidates before filtering and deduplication so the slider caps the search as well as model workload. |
| Eligible records with thin abstracts | Search Europe PMC when PubMed has two eligible trials whose abstracts lack comparative results for the requested outcome. Search Tavily if Europe PMC leaves that gap. | Mocked runs continued past two eligible PubMed studies despite both reporting numbers for a different outcome. Two usable Europe PMC abstracts stopped the automatic search. When Europe PMC returned no results, routing continued to Tavily. | Measure the reported evidence for the question as well as the eligibility count. |
| Temporary API failure | Mock transient retrieval errors followed by success. | The request test recovered on attempt three after backoff intervals of one and two seconds. | Keep retries bounded and record each attempt. |
| Persistent API failure | Mock a transient error across all three permitted attempts of a PubMed call. | Run `f6a91c73009149b9aba7327a24c2d33d` exhausted three calls, marked PubMed unavailable, and reported the empty mocked fallbacks. The test skipped the sleep intervals. | Preserve the source failure in the report and continue with other sources. |
| Invalid request or bad credentials | Stop without retrying a malformed request or authorization error. Record the cause and retain delivery status. | Simulated HTTP 400, 401, and 403 responses each made one attempt and displayed the status code. A missing Gmail credential produced a definite failure with zero send requests. The request error guidance is shared across those HTTP statuses. | Retry transient failures and surface invalid requests and access failures for correction. |
| Reject or leave without approving | Verify neither condition sends mail. | The automated tests observed zero send calls on reject and during preview. | Dispatch follows a separate approval event. |
| Request changes | A changed review version requires fresh approval. | The tests verified a new digest for a changed recipient and subject and blocked stale approval. The shared viewer test exposed no approval, rejection, editing or revision controls. | Freeze the full MIME payload and restrict delivery controls to operators. |
| Approve | Dispatch the exact approved preview once and confirm receipt in the test inbox. | The UI test delivered the exact MIME bytes once to a different recipient using a mock transport. Three historical real sends reached `accepted_by_gmail`. Recipient inbox confirmation is pending. | The provider acknowledgement and recipient confirmation are separate statuses. |
| Duplicate delivery attempt | One provider call for an identical message across repeated approvals. | The concurrency and reload tests each observed exactly one mock dispatch. | Claim the send transaction before calling Gmail. |
| Uncertain Gmail result | Block replay after a timeout with uncertain acceptance. | The mock transport test recorded `unknown` and blocked a second dispatch. | Check the destination inbox using the stored message ID. |

## Test inputs and checks

Use the demonstration question “What cardiovascular outcomes are reported in randomised trials that evaluate metformin in adults with type 2 diabetes?” Store the exact query sent to PubMed, retrieval time, result counts, stable IDs and any limits in the run evidence. Deliver the source-specific screening results even when eligible counts are zero. Run live integration separately from fault injection so the evaluator can distinguish provider observations from mocked responses.

- For screening tests, create small, clearly labelled fixtures that vary one criterion at a time. Include a non-randomised study, a clearly mismatched outcome and an abstract whose statement about the sample size is ambiguous. Check each verdict against the rule and its cited text. Keep fabricated test fixtures distinct from the supplied synthetic corpus.
- Check each synthesis claim against the cited record. Verify the direction of effect, comparator, outcome, reported sample size and other numbers where present. Check that omitted details are marked as unreported, and that excluded, unresolved and synthetic studies contribute zero claims to the real synthesis.
- For retry tests, inject a controllable clock or sleep function and assert attempt counts and backoff without waiting on provider downtime. Record whether the failure happened before dispatch or after a delivery request may have been accepted.
- For reports, preserve the actual evidence table and screening ledger from each source. For trace evidence, capture a complete normal run and at least one failure run, with their IDs cross-referenced in the evaluation table.

## Approval and delivery evidence

1. Authenticate the demonstrator’s Gmail test account with OAuth and the `https://www.googleapis.com/auth/gmail.send` scope. Address the message to that same test account and choose a subject that can be identified in the test inbox. Keep the test account’s client credentials and tokens out of the repository and evidence.
2. At the review prompt, capture the reviewed revision, payload digest, recipient, subject, synthesis, evidence table and citations. Then submit explicit approval. Capture the audit record linking the same digest to the decision, timestamp, delivery status and Gmail response ID.
3. Open the test account’s mailbox to verify receipt. Preserve a redacted preview, audit extract and inbox screenshot with a common run or message identifier. Record API acceptance and inbox receipt separately. Capture a rejection run with mock send count zero and the rejection event in the audit.
4. If the send result is uncertain, record the attempt and have the demonstrator inspect the mailbox manually using the subject and message identifier. Preserve the uncertainty while receipt is unverified.

## Trace evidence

Export the span tree or capture screenshots from Opik. Include the run ID, agent spans, tool calls, durations, result counts, sanitized error categories, retry attempts, Critic revision count, approval decision and delivery status. Record token counts whenever the model returns them. Keep exported traces to metadata such as source, record IDs, counts and status. Redact account addresses, authorization headers, credentials, tokens and any identifiers that expose credentials before sharing evidence.

The combined screening run `c43c964f0066490cad80302a2ce6d867` and injected timeout run `f6a91c73009149b9aba7327a24c2d33d` were replayed from local logs and read back from Opik. The exports are in `runtime/opik`. The original combined trace displayed 53 of its 86 spans as unnamed. Sending each completed span in one write keeps the name, timing, and status together. The replay contains all 86 named events.

Mock approval and rejection appear in trace `78041a6b83514430bdbb42d280b98e62`. It records zero dispatches after rejection and one call to the mock transport after approval.

## Failure investigated

The original Q3 run `a4d118838abf4afc82fcbb39fca0c8e2` screened three of 837 relevance-ranked PubMed results. The revised retrieval added the RCT publication type filter, raised the default cap to 50, and checked type and year before screening. Run `4a9a4a47638e4b199c9354eafb106c32` fetched 50 of 59 indexed matches and incorrectly included PMID42815506, which compared orforglipron with insulin glargine. The next run excluded that record and exposed a related add-on therapy error in PMID36129997. Both runs were superseded. Regression tests now require the assigned comparison to match the intervention, including for studies in which all arms received metformin as background therapy.

The latest rules excluded both records when replayed against the fetched abstracts. [ACHIEVE-4 record](https://pubmed.ncbi.nlm.nih.gov/42815506/) · [GRADE record](https://pubmed.ncbi.nlm.nih.gov/36129997/)

The final live run `2dbc3c33745a4ac2811092e210baba0e` screened 50 of 59 RCT-indexed PubMed matches and 50 additional Europe PMC records. It excluded 96 and marked four for review, so no public record entered the synthesis. Tavily returned search results and no usable abstract from the five publisher pages checked. The live run took about 4 minutes and 51 seconds on the laptop. These counts describe the retrieved records and the selected five-year window.

A custom SGLT2 search originally found eight PubMed candidates and included none. Adding drug names and both spellings of hospitalisation increased the live match count to 208. The revised screening run fetched ten candidates and included DECLARE–TIMI 58. A follow-up check on the fetched abstracts kept the study eligible and separated the composite endpoint from the hospitalisation-only estimate in the cited synthesis. [DECLARE–TIMI 58 record](https://pubmed.ncbi.nlm.nih.gov/30415602/)

TF-IDF gives a deterministic relevance order for the eight synthetic abstracts while screening every fixture to demonstrate includes, exclusions, and needs-review decisions.

## Aspirin search regression

The live regression repeated “In adults with type 2 diabetes, what do randomised trials published since 2015 report about aspirin and cardiovascular events?” on Ollama `qwen3.5:4b`. It used the same starting year and a cap of 8 per literature source to limit model calls. The original cap was 50 per source. Both runs predate the shared public search limit. Changes in verdict counts reflect both the revised search and the smaller sample.

| Scenario | Expected behaviour | Actual result | Lesson learned |
| --- | --- | --- | --- |
| Original saved run `c5c91b7d39d84e30bacb7b8e2915a7ff` | Search for aspirin in adults with type 2 diabetes and retain cardiovascular events as the outcome. | Population terms were absent from PubMed and Europe PMC. The outcome query used myocardial infarction and bare `mi`. PubMed fetched 50 of 444 matches. Across public sources, 90 records were excluded, 7 needed review, and none qualified. ASCEND needed review because of treatment citation validation. | Search expansion should preserve the protocol and leave eligibility to screening. |
| Live repeat `aspirin-regression-7f520e2b` | Preserve the diabetes concept and cardiovascular composites. Identify the evidence gap for ASCEND. | PubMed retrieved 8 of 115 matches, with ASCEND fourth. Europe PMC checked 8 of 860 and excluded 3 deterministically. Tavily returned no usable abstracts from the 5 publisher pages checked. Public verdicts were 15 excluded and 1 needs review. All 8 synthetic records were excluded. No study entered the synthesis. | The abstract supports aspirin versus placebo and a relevant composite. The exact population and outcomes reported for that population determine whether the results can enter the synthesis. |
| Targeted regression fixtures | Flag case reports, reviews, observational studies, and out-of-window years without a model call. Keep technical failures separate and show compact exclusion tables. | Automated checks covered the preserved query groups, the ASCEND-like population gap, publication metadata and year exclusions, compact HTML and text tables, and an unsupported model citation marked Screening incomplete. | Grounding failures and missing source details are different outcomes. |

ASCEND enrolled 15,480 adults with diabetes. The full paper reports that approximately 94% had type 2 diabetes. The application screened the public abstract and did not use a verified type 2–specific cardiovascular result for the synthesis. [PubMed record](https://pubmed.ncbi.nlm.nih.gov/30146931/) · [Full trial publication](https://www.nejm.org/doi/full/10.1056/NEJMoa1804988)

The regression, JSON report, and offline HTML preview made no Gmail calls.

## Walkthrough plan (8 minutes)

| Time | Show and explain |
| --- | --- |
| 0:00–0:45 | State the research question and assessment inclusion rules. Show where the synthetic records are identified. |
| 0:45–2:00 | Follow one live PubMed result and one local RAG result through retrieval. Show the source text, stable IDs and citation links. |
| 2:00–3:15 | Explain one include, one exclude and one needs-review decision. Show how the synthesis uses the included rows for its own source. |
| 3:15–4:30 | Open a weak-draft run and show the Critic finding, revision and stopping rule. Explain the prompt contracts and where the orchestrator enforces branching. |
| 4:30–5:45 | Show the review preview, approval record and single real self-delivery. Show the rejection test’s zero send calls and explain how an uncertain send is recorded. |
| 5:45–7:00 | Walk through a failure trace and the evidence behind one observed lesson. Show the test that confirms the improvement made in response. |
| 7:00–8:00 | Discuss one orchestration alternative, the main limitations and the use of AI coding assistance. |

For the failure discussion, record what was observed, the cause identified, the change made and the result of rerunning the check. Use a verified failure from the evaluation. For the alternative, compare the chosen coordinator with a graph framework and say when graph-managed transitions would earn their setup cost.
