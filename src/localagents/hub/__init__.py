"""The hub: the one way from the job side to the store, the config, the queue, the router and
the model endpoints (docs/superpowers/specs/2026-12-26-hub-boundary-design.md).

This package's ``__init__`` imports nothing: the status line loads one light module of it every
few seconds and must not pay for the router. Epic 7 fills it act by act.
"""
