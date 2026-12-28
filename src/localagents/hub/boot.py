"""The process's own hub, and the three things it reads: the store, the config loader and the
relay (story 7.10a, spec design review 19, "Who builds the hub").

Before this module the front built them at import and handed them to ``Hub`` as three callables,
so every hub-side process object was reached through ``server.py``. Built here instead: the
calibration runner and the router's tools, both hub side, ask ``boot`` for the store and the
relay, and the fronts ask ``local()`` for the hub. In step 2 of the project a front gets a client
from ``local()`` rather than these objects; the three callables stay inside ``Hub`` as they are.
"""
from __future__ import annotations

from ..jobs import JobStore
from ..registry import Registry
from ..shim import Shim
from .core import Hub

store = JobStore()
# each lambda reads THIS module's global at call time, so a test that replaces boot.store per
# test (tests/conftest.py) reaches the hub without any change of its own; the reg_of lambda the
# same way, so the tests that patch boot._reg reach the hub's tick too (story 7.5); the shim_of
# lambda likewise (story 7.7a): the relay object stays here, submit starts what the lambda
# answers, so patches on boot.shim (instance or module) are what the hub starts
hub = Hub(lambda: store, lambda: _reg(), lambda: shim)
shim = Shim(lambda jid: store.jobs.get(jid), endpoint_lookup=lambda name: _reg().endpoints.get(name))


def _reg() -> Registry:
    return Registry.load()


def local() -> Hub:
    """The process's one hub, built at this module's import. In step 2 of the project a front
    gets a client from here instead of the objects above."""
    return hub
