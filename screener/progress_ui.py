from time import monotonic, sleep

import streamlit as st

from .workflow import Progress


AGENTS = (
    ("retrieval", "⌕", "Retrieval"),
    ("eligibility", "☷", "Eligibility"),
    ("synthesis", "✎", "Summarizer"),
    ("critique", "◎", "Critic"),
)
STAGE_PROGRESS = {"retrieval": 8, "eligibility": 24, "synthesis": 70, "critique": 88}
MIN_STAGE_SECONDS = 1.2


class AgentProgress:
    def __init__(self):
        self.cards = st.empty()
        self.bar = st.progress(0, text="Starting workflow")
        self.seen = set()
        self.percent = 0
        self.detail = "Starting workflow"
        self.active = None
        self.stage_started = 0.0

    def hold_current_card(self):
        if self.active:
            remaining = MIN_STAGE_SECONDS - (monotonic() - self.stage_started)
            if remaining > 0:
                sleep(remaining)

    def update(self, event: Progress, *, render=True):
        if event.agent != self.active:
            if render:
                self.hold_current_card()
            self.active = event.agent
            self.stage_started = monotonic()
        self.seen.add(event.agent)
        progress = STAGE_PROGRESS[event.agent]
        detail = event.message
        if event.total:
            progress += int(38 * event.completed / event.total)
            detail += f" · {event.completed}/{event.total} records checked"
        # Retrieval can resume for a second source or a fallback. Keep the
        # global milestone bar steady while the active card follows the work.
        self.percent = max(self.percent, progress)
        self.detail = detail
        if render:
            self.render()

    def render(self):
        self.draw(self.active)
        self.bar.progress(self.percent, text=self.detail)

    def finish(self, cleared: bool):
        self.hold_current_card()
        self.active = None
        self.draw()
        self.bar.progress(100 if cleared else self.percent, text=(
            "Report ready for human review" if cleared else "Review stopped. See unresolved issues in the report."
        ))

    def draw(self, active=None):
        cards = []
        for agent, icon, title in AGENTS:
            state = "active" if agent == active else "visited" if agent in self.seen else "waiting"
            status = {"active": "Working", "visited": "Ran", "waiting": "Waiting"}[state]
            cards.append(f'<div class="flow-card {state}" role="group" aria-label="{title}, {status}">'
                         f'<span class="flow-icon" aria-hidden="true">{icon}</span><strong>{title}</strong></div>')
        self.cards.markdown('<div class="agent-flow" aria-live="polite">' + "".join(cards) + '</div>',
                            unsafe_allow_html=True)
