"""Run the same source checks over filesystem text or immutable Git blobs."""
from collections import Counter
from fnmatch import fnmatchcase


class Scan:
    def __init__(self, root, config, checks, source_type, *, classified_report, lexical_error=None):
        self.source_type = source_type
        self.classified_report = classified_report
        self.lexical_error = lexical_error
        self.root, self.config = root, config
        self.rows, self.partial, self.excluded = [], set(), []
        self.failed_inputs = set()
        self.files, self.suppressed = 0, Counter()
        self.checks = [(rule, check, options) for rule, check, options, _ in checks]
        self.report_classes = {rule: kind for rule, _, _, kind in checks}

    def emit(self, path, line, rule, message, symbol=''):
        if self.report_classes.get(rule, 'candidate') == 'coverage':
            self.partial.add(path)
        for item in self.config['exclude']:
            if (item['rule'] == rule and fnmatchcase(path, item['path'])
                    and fnmatchcase(symbol, item['symbol'])):
                self.suppressed[rule] += 1
                return
        self.rows.append({'file': path, 'line': line, 'rule': rule, 'severity': 'warn',
                          'symbol': symbol, 'message': message})

    def included(self, path):
        if any(fnmatchcase(path, mask) for mask in self.config['scope']['exclude']):
            self.excluded.append(path)
            return False
        return True

    def text(self, path, text, exists):
        self.files += 1
        source = self.source_type(path, text, exists)
        if self.lexical_error is not None and self.lexical_error(source):
            self.failed_inputs.add(path)
        for rule, check, options in self.checks:
            if rule != 'T000' and not source.valid:
                continue
            for line, message, symbol in check(source, options):
                if (type(line) is not int or line < 1 or not isinstance(message, str)
                        or not message or not isinstance(symbol, str)):
                    raise ValueError(f'{rule}: invalid finding tuple')
                self.emit(path, line, rule, message, symbol)

    def file(self, file):
        path = file.relative_to(self.root).as_posix()
        if not self.included(path):
            return
        if file.is_symlink():
            self.failed_inputs.add(path)
            self.emit(path, 1, 'T000', 'incomplete: symlink source not followed')
            return
        try:
            text = file.read_text(encoding='utf-8')
        except (OSError, UnicodeError) as error:
            self.failed_inputs.add(path)
            self.emit(path, 1, 'T000', f'incomplete: {error}')
            return
        self.text(path, text, lambda p: (self.root / p).is_file())

    def report(self):
        findings = sorted(self.rows, key=lambda r: (r['file'], r['line'], r['rule']))
        result = {'schema_version': 1, 'tool_version': '2', 'root': str(self.root), 'config': self.config,
                'coverage': {'mode': 'lexical_candidates_not_semantic_validation',
                             'files_scanned': self.files, 'partial_files': sorted(self.partial),
                             'excluded_files': self.excluded, 'suppressed': dict(self.suppressed)}}
        counts = dict(Counter(r['rule'] for r in findings))
        if not self.classified_report:
            result.update(counts=counts, findings=findings)
            return result
        coverage_rules = sorted(rule for rule, report_class in self.report_classes.items()
                                if report_class == 'coverage')
        coverage_findings = [row for row in findings if row['rule'] in coverage_rules]
        candidate_findings = [row for row in findings if row['rule'] not in coverage_rules]
        result.update({'coverage_rules': coverage_rules,
                'counts': counts,
                'candidate_counts': dict(Counter(r['rule'] for r in candidate_findings)),
                'coverage_counts': dict(Counter(r['rule'] for r in coverage_findings)),
                'summary': {'findings': len(findings),
                            'candidate_findings': len(candidate_findings),
                            'coverage_findings': len(coverage_findings)},
                'findings': findings})
        return result
