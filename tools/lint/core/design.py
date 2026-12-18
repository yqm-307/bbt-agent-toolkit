"""Shared rule registration and result contracts for design checks."""
# Source: bbtools-pub tools/lint/core/design.py.
from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import json


COMMON_MISSING_CODES = frozenset({
    'NO_AST', 'NO_INDEX', 'NO_BUILD_DB', 'NO_TARGET_GRAPH', 'NO_BOUNDARY_DECL',
    'NO_CONTRACT', 'NO_BASELINE', 'NO_HISTORY', 'NO_BEHAVIOR_HARNESS',
})


@dataclass(frozen=True)
class Check:
    source_ref: str
    slug: str
    kind: str
    run: object
    options: tuple = ()
    lexical: str = ''
    missing_codes: tuple = ()
    guidance: Callable[[bool], dict] | None = None
    opt_in: bool = False
    uses_shared: bool = False
    gap_ref: str = ''

    @property
    def key(self):
        return f'design.{self.slug}'

    @property
    def aliases(self):
        return (self.source_ref, self.slug)


def aliases(checks):
    result = {}
    for check in checks.values():
        for alias in check.aliases:
            if alias in checks or alias in result:
                raise ValueError(f'duplicate design check alias: {alias}')
            result[alias] = check.key
    return result


def canonical_key(value, checks, legacy):
    if value in checks:
        return value
    if value in legacy:
        return legacy[value]
    raise ValueError(f'unknown design check: {value}')


def sha(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def relationship(value):
    if isinstance(value, dict):
        return {k: relationship(v) for k, v in value.items()
                if k not in ('line', 'column', 'end_line', 'start_line', 'invariant_ref')}
    if isinstance(value, list):
        return [relationship(v) for v in value]
    return value


class Result:
    def __init__(self, check):
        self.check = check
        self.rows = []
        self.missing = {}
        self.provenance = {}
        self.status = 'manual_pending' if check.kind == 'manual' else 'not_reported'
        self.reason = None

    def validate_missing_code(self, code):
        if not isinstance(code, str) or (code not in COMMON_MISSING_CODES and code not in self.check.missing_codes):
            raise ValueError(f'design check {self.check.key}: unregistered missing-input code {code!r}')

    def gap(self, code, detail, *, uncovered=True):
        self.validate_missing_code(code)
        self.missing.setdefault(code, set()).add(detail)
        if uncovered:
            self.status = 'uncovered'
        if uncovered and self.reason is None:
            self.reason = code

    def static_only(self, **gaps):
        missing = {'NO_BEHAVIOR_HARNESS': 'no behavior replay; static facts only', **gaps}
        for code, detail in missing.items():
            self.gap(code, detail, uncovered=False)
        return list(missing)

    def add(self, file, line, symbol, message, facts, *, contract=None, status='candidate', missing=()):
        missing = list(missing)
        for code in missing:
            self.validate_missing_code(code)
        if self.check.kind == 'manual':
            status = 'manual_pending'
        if self.status == 'not_reported' or (self.status == 'candidate' and status == 'violation'):
            self.status = status
        fingerprint = 'sha256:' + sha(json.dumps(
            [self.check.key, file, symbol, relationship(facts)], sort_keys=True, ensure_ascii=False))
        self.rows.append(dict(key=self.check.key, status=status, severity='warn', file=file,
                              line=line, symbol=symbol or '-', message=message, facts=facts,
                              missing=missing, contract_ref=contract, fingerprint=fingerprint))
