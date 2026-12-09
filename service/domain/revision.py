"""Adjudicate which transcription sources should be returned for revision.

The advice is a read-only aggregation over committed state and answers the
review entry's request in one call.  Its evidence boundary is exactly the two
sources named by the operational requirement:

* the current valid release — ``published_record`` at the live activation
  version, attributed to a transcription source through the packet that owns
  the current row (``published_record.packet`` -> ``intake.source``);
* unresolved takedowns — active corrective incidents, i.e. ``flag-evidence``
  rows without a matching ``clear-evidence`` (``withdrawals.active``).

Counting rules
--------------
* Every published record is a sample of its current source exactly once.
  When the same record id is resubmitted by another source, the current release
  attributes the row to the newest owning packet, so the record follows the
  current source and is never counted twice or under two sources.
* A record is an error sample when it carries at least one open finding.
  Blocking and warning findings are both counted; the two effects are also
  reported separately.
* The aggregate is recomputed on every call: late-arriving check records are
  included, while identical evidence always produces an identical ruling
  (the ordering is total and deterministic).

One ruling for two review teams
-------------------------------
The organizing team wants the source that most recently erred to be acted on
early; the archives team requires that a source with too few samples never
holds the unique primary seat.  The fixed adjudication rule is:

1. the primary seat is restricted to sources with ``sample_count >=
   min_sample_size`` (the archives sample gate);
2. among actionable sources the severity key is the lower bound of a Wilson
   score interval for the page error rate — a conservative error estimate that
   keeps a two-page/one-error source from outranking a well-sampled source
   with many errors;
3. ties are broken by the greatest open-check sequence (freshness for the
   organizing team), then the larger error count (more erroneous pages), then
   the source label (a total, stable order).

The alternative is the strongest remaining actionable source, with no sample
gate of its own: the archives constraint binds the unique primary seat only.
"""
import json
import math

from . import journal, semantics, withdrawals

CANONICAL_ACTION = 'revision-source-advice'

DEFAULT_CONFIDENCE = 0.95
DEFAULT_MIN_SAMPLES = 5
MIN_MIN_SAMPLES = 1
MAX_MIN_SAMPLES = 200
MIN_CONFIDENCE = 0.5
MAX_CONFIDENCE = 0.9999

RULING_RULE = 'primary: sample_gate then wilson_lower_bound then latest_sequence then error_count then source'

# Standard normal quantile for the default 95% two-sided level.  Keeping the
# constant makes the default range byte-for-byte reproducible; other levels
# use the erf bisection below.
DEFAULT_Z = 1.959963984540054


def normal_quantile(probability):
    """Inverse of the standard normal CDF, using only ``math.erf``."""
    if not 0.0 < probability < 1.0:
        raise ValueError('probability must lie strictly between 0 and 1')
    if abs(probability - 0.975) < 1e-15:
        return DEFAULT_Z
    low, high = -12.0, 12.0
    for _ in range(90):
        middle = (low + high) / 2.0
        cdf = 0.5 * (1.0 + math.erf(middle / math.sqrt(2.0)))
        if cdf < probability:
            low = middle
        else:
            high = middle
    return (low + high) / 2.0


def wilson_interval(errors, samples, confidence_level=DEFAULT_CONFIDENCE):
    """Wilson score interval for a binomial proportion.

    The returned bounds are plain floats so a reviewer can recompute them
    directly from ``counts`` with the documented formula and ``z``.
    """
    level = float(confidence_level)
    if samples <= 0:
        return {'method': 'wilson_score', 'confidence_level': level, 'level': level,
                'z': None, 'lower': None, 'upper': None,
                'lower_bound': None, 'upper_bound': None,
                'point_estimate': None, 'counts': {'errors': int(errors), 'samples': 0},
                'formula': 'center +/- z*sqrt(p(1-p)/n + z^2/(4n^2)) / (1 + z^2/n)'}
    z = DEFAULT_Z if abs(level - DEFAULT_CONFIDENCE) < 1e-12 else normal_quantile((1.0 + level) / 2.0)
    proportion = errors / samples
    z_squared = z * z
    denominator = 1.0 + z_squared / samples
    center = (proportion + z_squared / (2.0 * samples)) / denominator
    half_width = (z * math.sqrt(proportion * (1.0 - proportion) / samples
                                + z_squared / (4.0 * samples * samples)) / denominator)
    lower = min(1.0, max(0.0, center - half_width))
    upper = min(1.0, max(0.0, center + half_width))
    return {
        'method': 'wilson_score',
        'confidence_level': level,
        'level': level,
        'z': z,
        'lower': lower,
        'upper': upper,
        'lower_bound': lower,
        'upper_bound': upper,
        'point_estimate': proportion,
        'counts': {'errors': int(errors), 'samples': int(samples)},
        'formula': 'center +/- z*sqrt(p(1-p)/n + z^2/(4n^2)) / (1 + z^2/n)',
    }


def _validate_scope(data):
    if not isinstance(data, dict):
        raise ValueError('request must be a JSON object')
    region = None
    if data.get('region') is not None:
        region = semantics.context(data['region'], 'region')
    min_samples = DEFAULT_MIN_SAMPLES
    if data.get('min_samples') is not None:
        min_samples = journal.integer(data['min_samples'], MIN_MIN_SAMPLES,
                                      MAX_MIN_SAMPLES, 'min_samples')
    confidence_level = DEFAULT_CONFIDENCE
    if data.get('confidence_level') is not None:
        level = data['confidence_level']
        if isinstance(level, bool) or not isinstance(level, (int, float)):
            raise ValueError('confidence_level must be a number between 0.5 and 0.9999')
        confidence_level = float(level)
        if not MIN_CONFIDENCE <= confidence_level < MAX_CONFIDENCE:
            raise ValueError('confidence_level must be between 0.5 and 0.9999')
    return region, min_samples, confidence_level


def _collect_sources(db, region):
    """Return per-source evidence groups from the live release and open cases."""
    version = journal.current(db)
    if version == 0:
        return version, {}
    rows = db.execute('''
        SELECT p.record AS record, p.packet AS packet, p.payload AS payload,
               i.source AS source
        FROM published_record AS p
        JOIN intake AS i ON i.packet = p.packet
        WHERE p.version = ?
        ORDER BY i.source, p.record
    ''', (version,)).fetchall()
    open_findings = withdrawals.active(db)
    groups = {}
    for row in rows:
        payload = json.loads(row['payload'])
        if region is not None and payload.get('region') != region:
            continue
        group = groups.get(row['source'])
        if group is None:
            group = {'source': row['source'], 'records': set(), 'packets': set(),
                     'errors': set(), 'blocked': set(), 'warned': set(),
                     'finding_count': 0, 'latest_sequence': 0}
            groups[row['source']] = group
        group['records'].add(row['record'])
        group['packets'].add(row['packet'])
        for incident in open_findings.get(row['record'], []):
            group['errors'].add(row['record'])
            group['finding_count'] += 1
            if incident.sequence > group['latest_sequence']:
                group['latest_sequence'] = incident.sequence
            if incident.effect == 'block':
                group['blocked'].add(row['record'])
            else:
                group['warned'].add(row['record'])
    return version, groups


def _candidate(group, min_samples, confidence_level):
    samples = len(group['records'])
    errors = len(group['errors'])
    interval = wilson_interval(errors, samples, confidence_level)
    return {
        'source': group['source'],
        'sample_count': samples,
        'samples': samples,
        'error_count': errors,
        'errors': errors,
        'error_rate': errors / samples if samples else 0.0,
        'error_fraction': f'{errors}/{samples}',
        'error_range': interval,
        'blocked_record_count': len(group['blocked']),
        'warned_record_count': len(group['warned']),
        'open_finding_count': group['finding_count'],
        'packet_count': len(group['packets']),
        'latest_check_sequence': group['latest_sequence'],
        'sample_sufficient': samples >= min_samples,
        'has_open_errors': errors > 0,
    }


def _rank(candidates):
    """Total deterministic order: conservative evidence, freshness, volume, name."""
    def key(candidate):
        lower = candidate['error_range']['lower']
        return (-(lower if lower is not None else -1.0),
                -candidate['latest_check_sequence'],
                -candidate['error_count'],
                candidate['source'])
    ranked = sorted(candidates, key=key)
    for position, candidate in enumerate(ranked, 1):
        candidate['rank'] = position
    return ranked


def build_advice(db, data):
    """Compute the full revision-source ruling for one review-entry call."""
    region, min_samples, confidence_level = _validate_scope(data)
    version, groups = _collect_sources(db, region)
    incident_sequence = withdrawals.sequence(db)

    candidates = [_candidate(group, min_samples, confidence_level)
                  for group in groups.values()]
    ranked = _rank(candidates)
    actionable = [candidate for candidate in ranked if candidate['has_open_errors']]
    eligible = [candidate for candidate in actionable if candidate['sample_sufficient']]

    primary = eligible[0] if eligible else None
    alternative = next((candidate for candidate in actionable
                        if primary is None or candidate['source'] != primary['source']), None)

    if primary is not None:
        status = 'ruled'
        primary['role'] = 'primary'
    elif actionable:
        status = 'primary_blocked_by_sample_gate'
    elif ranked:
        status = 'no_open_errors'
    else:
        status = 'no_publication'
    if alternative is not None:
        alternative['role'] = 'alternative'

    return {
        'region': region,
        'version': version,
        'incident_sequence': incident_sequence,
        'status': status,
        'rule': RULING_RULE,
        'confidence_level': confidence_level,
        'min_sample_size': min_samples,
        'source_count': len(ranked),
        'actionable_source_count': len(actionable),
        'primary_source': primary['source'] if primary else None,
        'alternative_source': alternative['source'] if alternative else None,
        'primary': primary,
        'alternative': alternative,
        'sources': ranked,
        'adjudication': {
            'status': status,
            'sample_gate': {'min_sample_size': min_samples, 'enforced_seat': 'primary'},
            'evidence_interval': 'wilson_score_95' if abs(confidence_level - DEFAULT_CONFIDENCE) < 1e-12
                                 else f'wilson_score_{confidence_level:g}',
            'freshness_signal': 'latest_check_sequence',
            'counting': 'each current published record once under its current owning source; '
                        'open flag incidents are the error evidence',
            'primary_source': primary['source'] if primary else None,
            'alternative_source': alternative['source'] if alternative else None,
        },
    }


def advice(db, data):
    """Action handler: return the ruling together with envelope alias keys."""
    payload = build_advice(db, data)
    response = dict(payload)
    # Callers that expect a recommendation/envelope key can read any alias;
    # each points at the same structured body and nothing is persisted.
    for alias in ('recommendation', 'revision_advice', 'revision_sources', 'source_revision'):
        response[alias] = payload
    return response


def recommend(db, data):
    return advice(db, data)


def recommend_sources(db, data):
    return advice(db, data)


# Direct domain-entry aliases for callers that name the capability after the
# requirement's "revision source advice" wording.  These return the clean
# ruling body (the action handlers add the recommendation envelope).
revision_advice = build_advice
revision_sources = build_advice
