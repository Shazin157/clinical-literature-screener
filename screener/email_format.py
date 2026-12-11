"""Render the report as an HTML email with styles supported by mail clients."""

from html import escape
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel


PARAGRAPH = 'margin:0 0 12px;line-height:1.55'
SECTION = 'margin:24px 0 10px;padding-bottom:6px;border-bottom:1px solid #d9e4e1;color:#164e45;font-size:20px'
CARD = 'padding:12px 16px;margin:0 0 12px;background:#f4f8f7;border:1px solid #d9e4e1;border-radius:6px'
ORIGINS = ("Public", "Synthetic")
DECISIONS = ("Include", "Exclude", "Needs review")


class EmailContent(BaseModel):
    origins: tuple[Literal["Public", "Synthetic"], ...] = ORIGINS
    decisions: tuple[Literal["Include", "Exclude", "Needs review"], ...] = DECISIONS
    summary: bool = True
    coverage: bool = True

    def sources(self, report):
        return [source for source in report.sources
                if ("Synthetic" if source.name=="Local RAG" else "Public") in self.origins]


def paragraph(text):
    return f'<p style="{PARAGRAPH}">{text}</p>'


def section(title):
    return f'<h2 style="{SECTION}">{escape(title)}</h2>'


def citation(record):
    label = escape(record.id)
    url = urlsplit(record.url)
    if record.origin == "Public" and url.scheme == "https" and url.hostname:
        return f'<a href="{escape(record.url, quote=True)}" style="color:#145f53">{label}</a>'
    return label


def table(headers, rows):
    cell = 'padding:8px;border-bottom:1px solid #d9e4e1;text-align:left;vertical-align:top'
    head = "".join(f'<th scope="col" style="{cell};background:#eef5f3">{escape(header)}</th>' for header in headers)
    body = "".join("<tr>"+"".join(f'<td style="{cell}">{value}</td>' for value in row)+"</tr>" for row in rows)
    return f'<table style="width:100%;border-collapse:collapse;font-size:13px"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>'


def render_email(report, content=None):
    content=content or EmailContent()
    scope = " · ".join(escape(value) for value in report.scope.model_dump().values())
    html = [
        '<div style="max-width:680px;margin:0 auto;padding:20px;color:#203530;font:15px Arial,sans-serif">',
        '<h1 style="font-size:25px;margin:0 0 12px;color:#164e45">Clinical literature screening report</h1>',
        paragraph(f"<strong>Research question</strong><br>{escape(report.question)}"),
        paragraph(f"<strong>Scope</strong><br>{scope}"),
        paragraph(f"<strong>Screened</strong> {escape(report.date)} · {escape(report.provider)} / {escape(report.model)}"),
    ]
    sources=content.sources(report) if content.coverage else []
    if sources:
        html.append(section("Search coverage"))
        if "Public" in content.origins and (budget_note:=getattr(report,"public_budget_note",None)):
            html.append(paragraph(escape(budget_note)))
        for source in sources:
            html.append(paragraph(f"<strong>{escape(source.name)}</strong> · {escape(source.status)}<br>{escape(source.note)}"))

    for origin, summary in report.summaries.items():
        if origin not in content.origins:
            continue
        origin_rows = [row for row in report.rows if row.record.origin == origin]
        rows = [row for row in origin_rows if row.verdict in content.decisions]
        if not content.summary and not rows:
            continue
        records = {row.record.id:row.record for row in origin_rows}
        html.append(section(f"{origin} evidence"))
        if content.summary:
            overall,ids=report.overall_takeaway(origin)
            html.append('<h3 style="font-size:16px;margin:12px 0 8px">Overall summary</h3>')
            references = ", ".join(citation(records[rid]) for rid in ids if rid in records)
            html.append(paragraph(escape(overall)+(f"<br><strong>Sources</strong> · {references}" if references else "")))
            if summary.claims:
                html.append('<h3 style="font-size:16px;margin:12px 0 8px">Individual study findings</h3>')
            for claim in summary.claims:
                record = records.get(claim.record_id)
                source = citation(record) if record else escape(claim.record_id)
                lines = "<br>".join(escape(line) for line in claim.statement.splitlines())
                html.append(paragraph(f"{lines}<br><strong>Source</strong> · {source}"))
        if not rows:
            continue
        detailed = [row for row in rows if row.verdict != "Exclude"]
        if detailed:
            html.append('<h3 style="font-size:16px;margin:12px 0 8px">Evidence table</h3>')
            html.append(table(("ID","Study","Year","Total","Decision"), [
                (citation(row.record),escape(row.record.title),str(row.record.year or "Unreported"),
                 str(row.total or "Unreported"),escape(row.verdict)) for row in detailed]))
        for row in detailed:
            record = row.record
            year = record.year or "Unreported"
            total = row.total if row.total is not None else "Unreported"
            html.append(f'<div style="{CARD}">')
            html.append(paragraph(f"<strong>{escape(row.verdict)} · {escape(record.title)}</strong><br>"
                                  f"{citation(record)} · {escape(record.via)} · Year {year} · Total {total}"))
            entries = [
                (criterion, fact) for criterion, fact in row.facts.items()
                if row.verdict == "Include" or fact.state != "pass"
            ]
            html.append('<ul style="margin:0;padding-left:20px;line-height:1.55">')
            for criterion, fact in entries:
                excerpt = f"<br>“{escape(fact.quote)}”" if fact.quote else ""
                html.append(f"<li><strong>{escape(criterion.capitalize())}</strong> · {escape(fact.reason)}{excerpt}</li>")
            html.append("</ul></div>")
        if "Exclude" in content.decisions and (excluded := report.exclusions(origin)):
            html.append('<h3 style="font-size:16px;margin:12px 0 8px">Excluded studies</h3>')
            html.append(table(("ID","Study","Year","Failed rule"), [
                (citation(records[item["ID"]]),escape(item["Study"]),escape(item["Year"]),
                 escape(item["Failed rule"])+f'<br>“{escape(item["Source excerpt"])}”' if item["Source excerpt"]
                 else escape(item["Failed rule"])) for item in excluded]))
    if report.problems:
        html.append(section("Unresolved issues"))
        html.extend(paragraph(escape(issue)) for issue in report.problems)
    footer="Abstract-level assessment."
    if "Synthetic" in content.origins and "Synthetic" in report.summaries:
        footer+=" Synthetic findings are fictional."
    html.append(paragraph(footer))
    html.append("</div>")
    return "".join(html)
