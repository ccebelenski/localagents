"""Story 7.7c: the retention prune is the hub tick's, on the first tick and then hourly."""

import asyncio
from types import SimpleNamespace

from localagents.hub import tick


def test_the_prune_runs_on_the_first_tick_and_then_once_per_period(monkeypatch):
    calls = []
    monkeypatch.setattr(tick, "prune", lambda days: calls.append(days))
    monkeypatch.setattr(tick, "_pruned_at", None)
    reg = SimpleNamespace(defaults=SimpleNamespace(job_retention_days=7))

    async def go():
        await tick._prune_if_due(reg)
        await tick._prune_if_due(reg)  # the next tick, ten seconds on: not due
        assert calls == [7]
        monkeypatch.setattr(tick, "_pruned_at", tick._pruned_at - tick.PRUNE_EVERY_S)
        await tick._prune_if_due(reg)

    asyncio.run(go())
    assert calls == [7, 7]


def test_a_prune_that_cannot_read_its_directories_costs_neither_the_tick_nor_a_retry_storm(monkeypatch):
    calls = []

    def unreadable(days):
        calls.append(days)
        raise OSError("permission denied")

    monkeypatch.setattr(tick, "prune", unreadable)
    monkeypatch.setattr(tick, "_pruned_at", None)
    reg = SimpleNamespace(defaults=SimpleNamespace(job_retention_days=7))

    async def go():
        await tick._prune_if_due(reg)
        await tick._prune_if_due(reg)

    asyncio.run(go())
    assert calls == [7]  # tried once, tried again when the period is over
