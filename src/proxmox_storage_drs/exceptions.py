# SPDX-FileCopyrightText: 2026 Bernd Zeimetz <bernd@bzed.de>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Exception hierarchy for the project.

Every error the tool can raise deliberately (as opposed to a bug surfacing as
an unhandled built-in exception) is a subclass of :class:`DrsError`, so
``cli.py`` can catch one type at its boundary, log it with context and exit
non-zero -- see AGENTS.md section 5 ("no bare except").
"""

from __future__ import annotations


class DrsError(Exception):
    """Base class for every error this project raises on purpose."""


class ConfigError(DrsError):
    """The configuration file is missing, unreadable or fails validation.

    See IMPLEMENTATION_PLAN.md section 11: an explicitly requested config that
    is invalid is always a hard failure, never a fallback to the default.
    """


class MetricsError(DrsError):
    """Prometheus could not be queried, or the response was unusable.

    See IMPLEMENTATION_PLAN.md section 3.3/3.4.
    """


class QueryTooLarge(MetricsError):
    """Prometheus refused a query because it would load too many samples or
    points -- Prometheus' own ``query.max-samples`` limit ("query processing
    would load too many samples into memory"), VictoriaMetrics'
    ``-search.maxSamplesPerQuery``/``-search.maxPointsPerTimeseries``, or the
    11,000-points-per-series resolution limit. A property of the request's
    *size*, not of the query: the same query over a shorter time range
    succeeds, which is what ``metrics.split_range_query()`` relies on.

    See IMPLEMENTATION_PLAN.md section 3.3/16.2.
    """


class PveApiError(DrsError):
    """The Proxmox VE API returned an error or an unusable response.

    See IMPLEMENTATION_PLAN.md section 3.5.

    ``transient`` is set when the API could not be *reached* (connection
    refused, timeout, a 5xx from the proxy or a node): the request says
    nothing about the cluster, and asking again later may well succeed.
    """

    transient = False


class PveUnreachableError(PveApiError):
    """A :class:`PveApiError` with ``transient`` set: the API could not be
    reached, or a node behind it could not answer."""

    transient = True


class TopologyError(DrsError):
    """The cluster topology could not be built from the API responses.

    See IMPLEMENTATION_PLAN.md section 3.5/3.6.
    """


class SolverError(DrsError):
    """Neither solver backend could produce a feasible or heuristic plan.

    See IMPLEMENTATION_PLAN.md section 5.5.
    """


class SchedulingDeadlock(DrsError):
    """No pending move in a plan is individually feasible right now.

    See IMPLEMENTATION_PLAN.md section 8.3. This is a reportable outcome, not
    a bug: the caller is expected to catch it and report the blocking set.
    """


class ExecutionError(DrsError):
    """A migration failed, or a precondition for executing one did not hold.

    See IMPLEMENTATION_PLAN.md section 9.4.
    """


class StateError(DrsError):
    """``state.path`` could not be written, or its advisory lock could not
    be manipulated.

    Deliberately **not** raised for a missing or corrupt state file on
    *read* -- IMPLEMENTATION_PLAN.md section 11.2 says "losing this file is
    safe but not free": ``state.load_state()`` degrades to an empty state
    and logs a warning instead, the same "do not fail the whole run over a
    non-essential input" choice ``show-load`` already makes for a
    Prometheus outage. This is raised only when the tool cannot do
    something it was actively asked to do: persist state, or take the
    advisory lock.
    """


class BundleError(DrsError):
    """A diagnostic bundle (IMPLEMENTATION_PLAN.md section 16) could not be
    written or read: a capture refused before fetching anything
    (``support.max_series_points`` exceeded), a malformed or missing
    ``manifest.json``/``config.yaml``, or a ``--replay`` cache miss -- the
    bundle has no recorded response for a query the engine just generated.
    The last case in particular must be loud and specific (section 16.5),
    never an empty result silently standing in for "no data".
    """


class RangeStepMismatch(BundleError):
    """``--replay`` found the requested range query, but at a different
    step than this run re-derives from ``config.metrics.step`` -- a bundle
    captured with ``collect-testdata --step`` overriding
    ``config.metrics.step`` for that one run (section 16.4), which
    ``manifest.json``'s own ``capture.step_seconds`` records but nothing in
    ``config.yaml`` does. Carries the step the bundle actually has
    (:attr:`actual_step_seconds`) so ``metrics.compute_disk_coverage()``/
    ``loadmodel._fetch_raw_quantity_series()`` can retry with it instead of
    guessing a third time -- a plain :class:`BundleError` here would be a
    hard, unrecoverable failure for a bundle that is otherwise perfectly
    good data, one column of it just needing size discovered from the file
    that already carries it (`replay.py`'s own ``_trim_range_result``).
    """

    def __init__(self, message: str, actual_step_seconds: float) -> None:
        super().__init__(message, actual_step_seconds)
        self.actual_step_seconds = actual_step_seconds
