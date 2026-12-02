"""Experiments, run by hand. Never imported by a scan or by `jobradar serve`.

Each module here answers one question about a source we can't read today, so
we can decide whether the real connector should change. Keeping them in a
separate package means deleting one (and its `pyproject.toml` extra) undoes
the experiment completely.
"""
