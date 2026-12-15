"""Standalone C++17 equivalents from the accepted pub P5 borrow tests.

No framework headers or config. clangd parses these snippets; they are never
linked or run. Markers are stable, human-authored source evidence expectations.
"""

import json
import shutil


KEYS = {
    'B01': 'design.vector-borrow-invalidation',
    'B06': 'design.vector-pop-borrow',
    'B22': 'design.string-view-invalidation',
    'I01': 'design.vector-iterator-borrow',
    'L01': 'design.buffer-length-origin',
    'S19': 'design.string-storage-borrow',
    'U01': 'design.unique-reset-borrow',
    'V02': 'design.vector-storage-borrow',
    'V03': 'design.vector-emplace-borrow',
    'V04': 'design.vector-emplace-result-borrow',
    'V05': 'design.vector-push-borrow',
}


def loan(name, owner, borrow, change, use):
    return f'''int {name}() {{
    {owner}; // {name} owner
    {borrow}; // {name} borrow
    {change}; // {name} change
    return {use}; // {name} use
}}
'''


def vector(name, borrow, change, use='r'):
    return loan(name, 'std::vector<int> v{1}', borrow, change, use)


def string(name, change):
    return loan(name, "std::string s(40, 'a')", 'std::string_view sv = s', change, 'sv[0]')


FILES = {
    'vector.cpp': '#include <vector>\n' + ''.join((
        vector('old_reference', 'int& r = v[0]', 'v.push_back(2)'),
        # A single use carries independent B06 and V02 evidence.
        vector('shared_use', 'auto& r = v.back()', 'v.pop_back(); // shared_use pop\n'
               '    v.reserve(100)'),
        vector('emplace', 'auto& r = v.front()', 'v.emplace_back(2)'),
        vector('emplace_result', 'auto& r = v.emplace_back(2)', '{ v.emplace_back(3); }'),
        vector('push_back', 'const auto& r = v.back()', 'v.push_back(2)'),
        vector('iterator', 'auto i = v.begin()', 'v.push_back(2)', '*i'),
    )) + '''
int reacquire_after_add() {
    std::vector<int> v{1};
    v.push_back(2);
    auto& fresh = v[0];
    return fresh;
}
int pop_keeps_other_elements() {
    std::vector<int> v{1, 2};
    auto& front = v.front();
    v.pop_back();
    return front;
}
int emplace_establishes_the_borrow() {
    std::vector<int> v{1};
    v.push_back(2);
    auto& fresh = v.emplace_back(3);
    return fresh;
}
int other_owner_and_early_iterator_read() {
    std::vector<int> v{1}, other{2};
    auto i = v.begin();
    other.clear();
    int before = *i;
    v.clear();
    auto fresh = v.cbegin();
    return before + (fresh == v.cend());
}
''',
    'string.cpp': '#include <string>\n#include <string_view>\n' + ''.join((
        string('old_view', "s += std::string(100, 'x')"),
        string('old_storage', "s = std::string(400, 'b'); // old_storage assign\n"
               '    s.reserve(800)'),
    )) + '''
int other_string_owner() {
    std::string s = "hello", other = "world";
    std::string_view sv = s;
    other += std::string(100, 'x');
    return sv[0];
}
int copied_or_reacquired() {
    std::string s(40, 'a');
    std::string copy = s;
    s.resize(400);
    std::string_view fresh = s;
    return copy[0] + fresh[0];
}
''',
    'handles.cpp': '#include <memory>\n#include <ostream>\n#include <string>\n' +
    loan('unique_reset', 'auto p = std::make_unique<int>(1)', 'int* r = p.get()',
         'p.reset(new int(2))', '*r') + '''
int fresh_pointer() {
    auto p = std::make_unique<int>(1);
    auto copy = *p;
    p.reset(new int(2));
    const auto fresh = p.get();
    return copy + *fresh;
}
void equal_size_different_origin(std::ostream& out) {
    const std::string a = "abc", b = "xyz";
    out.write(     // stream use
        a.data(),  // stream buffer
        b.size()); // stream length
    out.write(a.data(), a.size());
}
''',
}

# (file, marker prefix, mutation operation, optional earlier change marker).
# For B01/B22 the legacy facts have no separate operation member.
HITS = {
    'B01': ('vector.cpp', 'old_reference', None, None),
    'B06': ('vector.cpp', 'shared_use', 'pop_back', 'pop'),
    'B22': ('string.cpp', 'old_view', None, None),
    'I01': ('vector.cpp', 'iterator', 'push_back', None),
    'L01': ('handles.cpp', 'stream', None, None),
    'S19': ('string.cpp', 'old_storage', 'operator=', 'assign'),
    'U01': ('handles.cpp', 'unique_reset', 'reset', None),
    'V02': ('vector.cpp', 'shared_use', 'reserve', None),
    'V03': ('vector.cpp', 'emplace', 'emplace_back', None),
    'V04': ('vector.cpp', 'emplace_result', 'emplace_back', None),
    'V05': ('vector.cpp', 'push_back', 'push_back', None),
}

GAP_FILES = {
    'flow.cpp': '#include <vector>\n#include <memory>\n' +
    vector('nested', 'auto& r = v.front()',
           'int n = (v.emplace_back(2), 0)', 'r + n') +
    '''int rebound() {
    auto p = std::make_unique<int>(1); // rebound owner
    int* r = p.get(); // rebound borrow
    p.reset(new int(2)); // rebound change
    int prior = *r; // rebound use
    r = p.get(); // rebound rebind
    p.reset(new int(3));
    return prior + *r;
}
''',
}


def sites(source):
    return {line.partition('// ')[2].strip(): number
            for number, line in enumerate(source.splitlines(), 1) if '// ' in line}


def materialize(root, files, *, cdb_name='compile_commands.json'):
    driver = shutil.which('c++')
    if not driver:
        raise RuntimeError('a C++ driver and its C++17 standard-library headers are required')
    entries = []
    for name, source in sorted(files.items()):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding='utf-8')
        entries.append({'directory': str(root), 'file': str(path),
                        'arguments': [driver, '-std=c++17', '-c', str(path), '-o', str(path) + '.o']})
    cdb = root / cdb_name
    cdb.write_text(json.dumps(entries, indent=2) + '\n', encoding='utf-8')
    return cdb
