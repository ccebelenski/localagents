"""``python -m localagents``: the ``localagents`` script, for a caller that has the interpreter and
not the script's path (``localagents monitor start`` runs its child this way)."""

from . import main

if __name__ == "__main__":
    main()
