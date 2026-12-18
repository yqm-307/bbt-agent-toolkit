"""Aggregate evidence independently of build policy; incomplete always wins."""
import json

from check_packages import VERSION


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def validate_guide(guide):
    json.dumps(guide, sort_keys=True, allow_nan=False)
    if not isinstance(guide['solutions'], list) or not guide['solutions']:
        raise ValueError('expected guidance solutions')
    fields = [guide[k] for k in ('title', 'why', 'bad_example', 'caveats')]
    fields.extend(s[k] for s in guide['solutions'] for k in ('intent', 'advice', 'example'))
    if not all(map(nonempty, fields)):
        raise ValueError('expected non-empty guidance text, examples and repair advice')


class Report:
    def __init__(self, lang, advisory):
        self.zh = lang == 'zh'
        self.advisory = advisory
        self.data: dict = dict(schema_version=1, tool=dict(name='bbt-check', version=VERSION),
                         packages=[], checks=[], findings=[], gaps=[], guidance={}, provenance={},
                         targets=[], parsed=[], metrics=dict(processes=0, tu_ast=0, header_ast=0))

    def gap(self, code, reason, file='.', line=1, rule='INPUT'):
        self.data['gaps'].append(dict(id=rule, code=code, file=file, line=line, reason=reason))

    def collect_gaps(self, result):
        for code, details in sorted(result.missing.items()):
            for detail in sorted(details):
                if not nonempty(detail):
                    raise ValueError('expected non-empty gap reason')
                if code == 'NO_AST' and detail in self.data['targets'] and detail not in self.data['parsed']:
                    continue  # The driver already reported the missing TU and its cause.
                path, _, rest = detail.partition(':')
                number = rest.partition(':')[0]
                self.gap(code, detail, path, int(number) if number.isdecimal() else 1,
                         result.check.gap_ref or result.check.source_ref)

    def collect(self, package, result):
        check = result.check
        for row in result.rows:
            try:
                self.add_finding(package, check, row)
            except (ValueError, KeyError, TypeError, RecursionError) as error:
                self.gap('RESULT', f'{package}/{check.key}: {error!r}; verify finding', rule=check.source_ref)
        self.collect_gaps(result)
        if result.provenance:
            json.dumps(result.provenance, sort_keys=True, allow_nan=False)
            self.data['provenance'][check.key] = result.provenance
        if result.rows and check.guidance:
            guide = check.guidance(self.zh)
            validate_guide(guide)
            self.data['guidance'][check.key] = guide
        elif any(row['status'] == 'violation' for row in result.rows):
            raise ValueError('violations require guidance with examples and repair advice')

    def add_finding(self, package, check, row):
        if package != 'generic':
            json.dumps(row, sort_keys=True, allow_nan=False)
        if (not nonempty(row['file']) or type(row['line']) is not int or row['line'] < 1
                or not nonempty(row['symbol']) or not nonempty(row['message'])):
            raise ValueError('invalid finding location, symbol or message')
        if row['status'] not in ('candidate', 'violation'):
            raise ValueError(f"unsupported finding status {row['status']!r}")
        violation = row['status'] == 'violation'
        finding = dict(row, package=package, id=check.source_ref, source_ref=check.source_ref,
                       severity='error' if violation and not self.advisory else 'warning')
        if self.zh and package == 'generic':
            from rules import message_zh
            finding['message'] = message_zh(finding)
        self.data['findings'].append(finding)
        if violation and (not nonempty(row['contract_ref']) or not isinstance(row['facts'], dict) or not row['facts']):
            self.gap('RESULT', f'{package}/{check.key}: supply contract and non-empty facts for violation',
                     row['file'], row['line'], check.source_ref)

    def emit(self, output, sources):
        rows = self.data['findings']
        rows.sort(key=lambda r: (r['file'], r['line'], r['key'], r['symbol'], r['fingerprint']))
        status = 2 if self.data['gaps'] else int(any(r['severity'] == 'error' for r in rows))
        self.data['exit'] = status
        if output == 'json':
            print(json.dumps(self.data, ensure_ascii=False, sort_keys=True))
        else:
            pending = self.data['guidance'].copy()
            for row in rows:
                print(one_line(f"{row['file']}:{row['line']}: {row['severity']} [{row['id']}] "
                               f"{row['key']}: {row['message']}"))
                if row['package'] == 'generic' and ('borrow' in row['facts'] or 'buffer' in row['facts']):
                    print_safety_sites(sources[row['file']].split('\n'), row['facts'], self.zh)
                else:
                    if row['contract_ref']:
                        print('  contract: ' + one_line(row['contract_ref']))
                    print('  ' + one_line(json.dumps(row['facts'], ensure_ascii=False)))
                if guide := pending.pop(row['key'], None):
                    print_guidance(guide, self.zh)
            for gap in self.data['gaps']:
                print(one_line(f"{gap['file']}:{gap['line']}: incomplete [{gap['id']}] "
                               f"{gap['code']}: {gap['reason']}"))
            print(f"bbt-check {VERSION}: {len(self.data['parsed'])}/{len(self.data['targets'])} TU, "
                  f"{len(rows)} findings, {len(self.data['gaps'])} gaps")
            if coverage := self.data.get('stack_coverage'):
                print('Stack coverage: ' + one_line(json.dumps(coverage, ensure_ascii=False)))
        return status


def one_line(value):
    return ''.join(c if c.isprintable() else ascii(c)[1:-1] for c in str(value))


def print_safety_sites(lines, facts, chinese):
    if 'buffer' in facts:
        keys = ('buffer', 'length', 'use')
        labels = ('缓冲区', '长度', '使用') if chinese else keys
    else:
        keys = ('owner', 'borrow', 'change', 'use')
        labels = ('所有者', '借用', '修改', '使用') if chinese else keys
    sites = {}
    for role, label in zip(keys, labels):
        sites.setdefault(facts[role]['line'], []).append(label)
    width = len(str(max(sites)))
    for n, roles in sorted(sites.items()):
        mark = '>' if n == facts['use']['line'] else '+'
        source = lines[n - 1].expandtabs(4) if 1 <= n <= len(lines) else ('源码不可用' if chinese else 'source unavailable')
        print(f"{mark} {n:{width}} | {one_line(source)}  ← {' / '.join(roles)}")


def print_guidance(guide, chinese):
    def example(code):
        for line in code.splitlines():
            print('    ' + one_line(line))

    print('  ' + guide['title'])
    print(('  原因：' if chinese else '  Why: ') + guide['why'])
    print('  错误示例：' if chinese else '  Bad example:')
    example(guide['bad_example'])
    for fix in guide['solutions']:
        print(('  建议：' if chinese else '  Fix: ') + fix['intent'] + ' — ' + fix['advice'])
        example(fix['example'])
    print(('  注意：' if chinese else '  Note: ') + guide['caveats'])
