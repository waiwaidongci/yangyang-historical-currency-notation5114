"""Compatibility entry module for the revision-source advice capability.

The implementation lives in :mod:`service.domain.revision`; this module only
re-exports its public surface so callers using the plural module name keep
working.
"""
from .revision import (
    CANONICAL_ACTION,
    DEFAULT_CONFIDENCE,
    DEFAULT_MIN_SAMPLES,
    RULING_RULE,
    advice,
    build_advice,
    normal_quantile,
    recommend,
    recommend_sources,
    revision_advice,
    revision_sources,
    wilson_interval,
)


def revision_source_advice(db, data):
    return advice(db, data)
