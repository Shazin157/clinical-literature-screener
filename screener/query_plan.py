"""Propose editable PubMed terms while keeping filters and eligibility separate."""

import re
from typing import Annotated, Callable

from pydantic import BaseModel, Field, StringConstraints, field_validator

SearchTerm = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=80)]


class PubMedPlan(BaseModel):
    intervention_terms: list[SearchTerm] = Field(min_length=1, max_length=6)
    outcome_terms: list[SearchTerm] = Field(min_length=1, max_length=6)

    @field_validator("intervention_terms", "outcome_terms")
    @classmethod
    def check_terms(cls, terms):
        if any(not re.fullmatch(r"[\w][\w .+'/-]*", term) for term in terms):
            raise ValueError("Use plain medical terms without PubMed tags or query punctuation.")
        return list(dict.fromkeys(" ".join(term.casefold().split()) for term in terms))

    def render_terms(self, format_term: Callable[[str], str], extra_outcomes=()):
        outcomes = dict.fromkeys("myocardial infarction" if term=="mi" else term for term in self.outcome_terms)
        if outcomes.keys() & HEART_FAILURE_ADMISSIONS:
            outcomes.update(dict.fromkeys(HEART_FAILURE_ADMISSIONS))
        outcomes.update(dict.fromkeys(extra_outcomes))
        groups = (self.intervention_terms, outcomes)
        return " AND ".join("("+ " OR ".join(map(format_term,terms))+")" for terms in groups)

    def pubmed_terms(self):
        return self.render_terms(lambda term:f'"{term}"[tiab]')


HEART_FAILURE_ADMISSIONS = (
    "heart failure hospitalisation", "heart failure hospitalization",
    "hospitalisation for heart failure", "hospitalization for heart failure",
)


def suggest_pubmed_plan(question, scope, model):
    return model.ask(
        "PubMed query planner",
        "Suggest up to six short search terms each for the intervention and the outcome. Terms in the same group "
        "are interchangeable search alternatives joined with OR. Keep the intended concepts from the scope. "
        "Use spelling variants and established synonyms. Prefer full medical terms over ambiguous abbreviations "
        "such as MI. Preserve a broad cardiovascular endpoint and include relevant composite outcomes. For a drug class, include common "
        "members if you are sure of their names. Use generic and brand names only for the same drug. "
        "Do not invent names or substitute a different drug, outcome, or population. Do not add search operators, "
        "publication types, dates, or PubMed tags. If a term seems ambiguous, retain the scope's wording.",
        {"question":question,"scope":scope.model_dump()},PubMedPlan,
    )
