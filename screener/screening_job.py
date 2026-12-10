"""Run screening off the Streamlit thread so the Stop button stays responsive."""

from concurrent.futures import Future
from queue import SimpleQueue
from threading import Event, Thread
from time import monotonic
from uuid import uuid4

from . import workflow
from .core import ScreeningStopped, Trace
from .progress_ui import MIN_STAGE_SECONDS
from .providers import Model


class ScreeningJob:
    def __init__(self, question, scope, mode, recent, cap, web, provider, model_name, query_plan=None):
        self.id = uuid4().hex
        self.stop = Event()
        self.result = Future()
        self.pending = SimpleQueue()
        self.events = []
        Thread(target=self._work, args=(question, scope, mode, recent, cap, web, provider, model_name, query_plan),
               name="literature-screening", daemon=True).start()

    def _work(self, question, scope, mode, recent, cap, web, provider, model_name, query_plan):
        try:
            report = self._run(question, scope, mode, recent, cap, web, provider, model_name, query_plan)
        except Exception as exc:
            self.result.set_exception(exc)
        else:
            self.result.set_result(report)

    def _run(self, question, scope, mode, recent, cap, web, provider, model_name, query_plan):
        trace = Trace(self.id, provider, model_name, stop_event=self.stop)
        active = None
        stage_started = 0.0

        def hold_stage():
            if active:
                trace.wait(max(0.0, MIN_STAGE_SECONDS - (monotonic() - stage_started)))

        def progress(event):
            nonlocal active, stage_started
            trace.check_stopped()
            if event.agent != active:
                hold_stage()
                active, stage_started = event.agent, monotonic()
            self.pending.put(event)

        try:
            with trace.span("orchestrator"):
                model = Model(provider, model_name, trace)
                report = workflow.run(question, scope, mode, recent, cap, web, model, trace, progress,
                                      query_plan=query_plan)
                hold_stage()
                trace.check_stopped()
            return report
        except ScreeningStopped:
            trace.emit("orchestrator.cancelled", "cancelled")
            raise
        finally:
            trace.finish()
