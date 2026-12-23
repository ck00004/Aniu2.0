"""Parallel, read-only model comparisons; no production plan or trade tool is provided."""

from concurrent.futures import ThreadPoolExecutor
from time import monotonic
from app.db.models import ShadowRecord
from .budget import Budget, scope
from .team import opinion

FROZEN = {
    "as_of",
    "feeds",
    "watch",
    "overview",
    "market",
    "breadth",
    "origins",
    "feedback",
    "industries",
    "stocks",
    "memory",
    "prior",
    "portfolio",
    "missing",
}


def compare(db, run_id, snapshot, settings, options, variants):
    inputs = {k: v for k, v in snapshot.items() if k in FROZEN}
    if not inputs.get("as_of") or not variants:
        return []

    def simulate(spec):
        model = spec.model or settings.llm_model
        budget = Budget(options)
        token = scope.set(budget)
        start = monotonic()
        try:
            note = opinion(
                "shadow",
                inputs,
                settings,
                options,
                model=model,
                instruction=spec.strategy,
            )
            budget.check()
            note["latency_ms"] = round((monotonic() - start) * 1000)
            note["usage"] = budget.report()
            return note
        except Exception:
            return None
        finally:
            scope.reset(token)

    output = []
    with ThreadPoolExecutor(
        max_workers=len(variants) if options.parallel else 1
    ) as executor:
        for spec, result in zip(variants, executor.map(simulate, variants)):
            model = spec.model or settings.llm_model
            if result is None:
                output.append(dict(model=model, ok=False))
                continue
            record = ShadowRecord(
                run_id=run_id, model=model, strategy=spec.strategy, result=result
            )
            db.add(record)
            output.append(dict(model=model, ok=True))
    db.flush()
    return output
