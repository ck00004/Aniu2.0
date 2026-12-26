"""Parallel, read-only model comparisons; no production plan or trade tool is provided."""

from concurrent.futures import ThreadPoolExecutor
from time import monotonic
from app.db.models import ShadowRecord
from app.services.memory_policy import safe_snapshot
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


def frozen_inputs(snapshot, *, reviewed_only=False):
    """Apply the same evidence cutoff to both arms. Legacy memory is unverified."""
    inputs = {k: v for k, v in snapshot.items() if k in FROZEN}
    if "memory" in inputs:
        inputs["memory"] = [
            item for item in (inputs["memory"] or [])
            if safe_snapshot(item)
            and (not reviewed_only or item.get("trust_level") == "L2")
        ]
    return inputs


def compare_memory(inputs, baseline, reviewed):
    def stances(note):
        return {idea["symbol"]: idea["stance"] for idea in note.get("ideas", [])}

    current, control = stances(baseline), stances(reviewed)
    overview = inputs.get("overview") or {}
    portfolio = inputs.get("portfolio") or {}
    return dict(
        as_of=inputs.get("as_of"), without_l3=reviewed,
        unverified=sum(item.get("trust_level") != "L2" for item in inputs.get("memory", [])),
        changes=[dict(symbol=code, with_l3=current.get(code), without_l3=control.get(code))
                 for code in sorted(set(current) | set(control)) if current.get(code) != control.get(code)],
        empty_account=(portfolio.get("position_count") == 0 if portfolio.get("positions_known") else None),
        quotes=len(overview.get("quotes", [])), requested=overview.get("total"),
        evidence_complete=overview.get("complete") is True and not inputs.get("missing"),
    )


def compare(db, run_id, snapshot, settings, options, variants):
    inputs = frozen_inputs(snapshot)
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
