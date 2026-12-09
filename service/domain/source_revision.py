"""Compatibility entry module for source revision advice.

The implementation lives in :mod:`service.domain.revision`; this module only
re-exports its public surface for callers that name the capability after the
source revision workflow.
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


def source_revision_advice(db, data):
    return advice(db, data)
