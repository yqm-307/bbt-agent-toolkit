"""Clangd AST input for design checks. A CDB is data, never a command to run."""
# Source: bbtools-pub tools/lint/core/design_ast.py.
from collections import deque
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import selectors
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
from urllib.parse import unquote, urlsplit


def source_range(text, span):
    lines = text.splitlines(keepends=True)

    def offset(pos):
        row = pos['line']
        if row == len(lines) and pos['character'] == 0:
            return len(text)
        prefix = lines[row].encode('utf-16-le')[:pos['character'] * 2].decode('utf-16-le')
        return sum(map(len, lines[:row])) + len(prefix)

    return text[offset(span['start']):offset(span['end'])]


def location(path, node):
    return {'path': path, 'line': line(node)}


def call_ref(node):
    if node['kind'] in ('Call', 'CXXMemberCall', 'CXXOperatorCall') and children(node):
        callee = children(node)[0]
        while callee['kind'] in ('ImplicitCast', 'Paren') and len(children(callee)) == 1:
            callee = children(callee)[0]
        if callee['kind'] in ('DeclRef', 'Member'):
            return callee
    return None


def direct_calls(node):
    for child in walk(node):
        if (callee := call_ref(child)) is not None:
            yield child, callee


def split_if(node):
    parts = children(node)
    if node['kind'] != 'If' or len(parts) < 2:
        return None, None, None
    has_else = ' has_else' in node.get('arcana', '')
    if has_else and len(parts) >= 3:
        return parts[-3], parts[-2], parts[-1]
    return parts[-2], parts[-1], None


def definition_ids(node):
    previous = re.search(r'\bprev (0x[0-9a-f]+)', node.get('arcana', ''))
    return {address(node), previous[1]} if previous else {address(node)}


def functions(tree):
    return [node for node in walk(tree) if function(node) and node.get('detail') and 'range' in node]


def before_comment(text, n):
    return text.splitlines()[n - 2].strip() if n >= 2 and text.splitlines()[n - 2].strip().startswith(('/', '*')) else ''


class AstError(ValueError):
    pass


# Kept verbatim: they change what the parse means, so dropping them would analyze the
# wrong source, and none of them executes anything or redirects output in a syntax-only run.
# The -std pattern covers both C and C++ spellings (c11, gnu17, c++20, gnu++2b, ...).
KEEP_ARGUMENTS = re.compile(
    r'(?:-std=(?:gnu|c)(?:\+\+)?(?:89|90|98|99|03|11|14|17|20|23|26|2a|2b|2c|2x)'
    r'|-[DU][A-Za-z_]\w*(?:=[^\x00\r\n]*)?'
    r'|-O(?:[0123gsz]|fast)?|-pthread'
    r'|-f(?:no-)?(?:pic|PIC|pie|PIE)'
    r'|-f(?:no-)?(?:exceptions|rtti)'
    r'|-f(?:no-)?(?:signed-char|unsigned-char|signed-bitfields|short-enums|short-wchar))\Z')

# Diagnostic and warning switches never change what the parse means; CMake emits them
# wholesale. Unknown -W/-f(diagnostic|debug|color|report|record) spellings are dropped
# here on purpose: anything outside these families still falls to default-deny below.
IGNORED = re.compile(
    r'(?:-W[^\x00\r\n]*'
    r'|-w'
    r'|-g[0123]?'
    r'|-f(?:diagnostics|diagnostic|debug|color|report|record|verbose-asm)[^\x00\r\n]*'
    r'|-f(?:no-)?stack-usage|-f(?:no-)?callgraph-info(?:=(?:su|da)(?:,(?:su|da))?)?'
    r'|-MD|-MMD|-MP)\Z')

# Output/dependency-file targets consume one value; the value is validated and discarded,
# never forwarded, so a syntax-only run cannot produce file side effects.
PAIRED_IGNORED = frozenset({'-o', '-MF', '-MT', '-MQ'})

INCLUDE_FLAGS = ('-I', '-isystem', '-iquote')
SOURCE_LANGUAGES = frozenset({'c', 'c++', 'c-header', 'c++-header'})


def rebuild_args(directory, path, args):
    """Rebuild a syntax-only argv. Never execute the driver or forward output paths."""
    safe = ['/usr/bin/c++', '-fsyntax-only']
    language = None
    source_count = 0
    args = iter(args)
    for arg in args:
        if arg.startswith(INCLUDE_FLAGS):
            if arg in INCLUDE_FLAGS:
                flag, value = arg, next(args, '')
            else:
                flag = next(flag for flag in INCLUDE_FLAGS if arg.startswith(flag))
                value = arg[len(flag):]
            if not value or value.startswith(('-', '@')):
                raise AstError(f'invalid include directory {arg!r}')
            # A missing component before '..' must still prevent include lookup.
            safe.extend((flag, os.path.join(directory, value)))
        elif arg == '-x':
            value = next(args, '')
            if value not in SOURCE_LANGUAGES:
                raise AstError(f'unsupported source language {value!r}')
            language = value
        elif arg.startswith('-Wp,'):
            forwarded = arg[4:].split(',')
            if not all(re.fullmatch(r'-[DU][A-Za-z_]\w*(?:=[^\x00\r\n]*)?', value)
                       for value in forwarded):
                raise AstError(f'unsupported preprocessor forwarding option {arg!r}')
            safe.append(arg)
        elif arg in PAIRED_IGNORED:
            value = next(args, '')
            if not value or value.startswith(('-', '@')):
                raise AstError(f'invalid value after {arg}')
        elif IGNORED.fullmatch(arg):
            continue
        elif KEEP_ARGUMENTS.fullmatch(arg):
            safe.append(arg)
        elif arg in ('-c', '-fsyntax-only'):
            continue
        elif not arg.startswith(('-', '@')) and (directory / arg).resolve() == path:
            source_count += 1
        else:
            raise AstError(f'unsupported CDB option {arg!r}')
    if source_count != 1:
        raise AstError(f'expected exactly one source input matching {path}, got {source_count}')
    language = language or ('c' if path.suffix == '.c' else 'c++')
    safe.extend(('-x', language))
    return safe


def _cdb_path(entry, field):
    value = entry.get(field)
    if not isinstance(value, str) or not value or '\x00' in value:
        raise AstError(f'{field} must be a nonempty path string without NUL')
    path = Path(value)
    if field == 'directory' and not path.is_absolute():
        raise AstError('directory must be an absolute path')
    return path


def commands(root, cdb, paths):
    if cdb is None:
        entries = []
        for path in paths:
            language = 'c' if Path(path).suffix == '.c' else 'c++'
            standard = '-std=c11' if language == 'c' else '-std=c++17'
            entries.append({'directory': str(root), 'file': path,
                            'arguments': ['c++', standard, '-I', str(root), path]})
    else:
        entries = json.loads(cdb.read_text(encoding='utf-8'))
    if not isinstance(entries, list):
        raise AstError('CDB must be an array')
    selected = {}
    skipped = {}
    allowed = set(paths)
    for index, entry in enumerate(entries):
        key = f'<cdb:{index}>'
        try:
            if not isinstance(entry, dict):
                raise AstError('expected an object')
            file = _cdb_path(entry, 'file')
            directory = None
            # An absolute file can determine scope without a working directory.
            if not file.is_absolute():
                directory = _cdb_path(entry, 'directory')
                file = directory / file
            try:
                path = file.resolve(strict=True)
            except FileNotFoundError:
                # Missing paths can still identify an unrelated file or a selected TU.
                path = file.resolve()
                missing_file = True
            else:
                missing_file = False
            if not path.is_relative_to(root):
                continue
            relative = path.relative_to(root).as_posix()
            if relative not in allowed or relative in skipped:
                continue
            key = relative
            if directory is None:
                directory = _cdb_path(entry, 'directory')
            if not directory.is_dir():
                raise AstError('working directory does not exist or is not a directory')
            directory = directory.resolve(strict=True)
            if missing_file:
                raise AstError('file path does not exist')
            if 'arguments' in entry:
                args = entry['arguments']
            elif isinstance(entry.get('command'), str):
                args = shlex.split(entry['command'])
            else:
                args = None
            if (not isinstance(args, list) or not args
                    or any(not isinstance(arg, str) or '\x00' in arg for arg in args)
                    or not args[0].strip()):
                raise AstError('expected a nonempty command with a driver and string arguments without NUL')
            safe = rebuild_args(directory, path, args[1:])
        except (ValueError, OSError, RuntimeError) as error:
            selected.pop(key, None)
            skipped[key] = f'CDB entry {index}: {error}'
            continue
        command = {'directory': str(root), 'file': str(path), 'arguments': [*safe, str(path)]}
        if relative in selected and selected[relative] != command:
            del selected[relative]
            skipped[relative] = f'CDB entry {index}: multiple build configurations'
            continue
        selected[relative] = command
    # Files missing from the CDB deliberately get no fabricated configuration: parsing
    # them under guessed flags would manufacture coverage, so they stay partial instead.
    return selected, skipped


class Clangd:
    def __init__(self, process, timeout, metrics=None):
        self.process = process
        self.timeout = timeout
        self.metrics = metrics
        self.buffer = bytearray()
        self.request_id = 0
        self.diagnostics = {}

    def send(self, method, params, request=False):
        message = {'jsonrpc': '2.0', 'method': method, 'params': params}
        if request:
            self.request_id += 1
            message['id'] = self.request_id
        body = json.dumps(message).encode()
        self.process.stdin.write(f'Content-Length: {len(body)}\r\n\r\n'.encode() + body)
        self.process.stdin.flush()

    def call(self, method, params, *, metric=None):
        self.send(method, params, request=True)
        if self.metrics is not None and metric is not None:
            self.metrics[metric] += 1
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)
            deadline = time.monotonic() + self.timeout

            def read():
                if not selector.select(max(0, deadline - time.monotonic())):
                    raise AstError(f'clangd timed out: {method}')
                chunk = os.read(self.process.stdout.fileno(), 65536)
                if not chunk:
                    raise AstError(f'clangd stopped: {method}')
                self.buffer.extend(chunk)

            while True:
                while (end := self.buffer.find(b'\r\n\r\n')) < 0:
                    read()
                    if len(self.buffer) > 65536:
                        raise AstError('invalid clangd response header')
                size = int(self.buffer[:end].split(b':', 1)[1].strip())
                start = end + 4
                if not 0 < size <= 64 * 1024 * 1024:
                    raise AstError('clangd response exceeds size limit')
                while len(self.buffer) < start + size:
                    read()
                message = json.loads(self.buffer[start:start + size])
                del self.buffer[:start + size]
                if message.get('method') == 'textDocument/publishDiagnostics':
                    p = message['params']
                    self.diagnostics[p['uri']] = p['diagnostics']
                if message.get('id') == self.request_id and 'method' not in message:
                    if 'error' in message:
                        raise AstError(f"clangd {method}: {message['error']['message']}")
                    return message['result']


@contextmanager
def open_document(clangd, uri, text):
    doc = {'uri': uri}
    clangd.send('textDocument/didOpen', {'textDocument': dict(doc, languageId='cpp', version=1, text=text)})
    try:
        yield doc
    finally:
        clangd.send('textDocument/didClose', {'textDocument': doc})


def set_probe_command(clangd, path, command):
    # Use this TU's sanitized flags, not clangd's heuristic choice of another includer.
    clangd.send('workspace/didChangeConfiguration', {'settings': {'compilationDatabaseChanges': {
        str(path): {'workingDirectory': command['directory'],
                    'compilationCommand': [*command['arguments'][:-1], str(path)]},
    }}})


def local_header(root, uri):
    # Unlike explicit declaration probes, hover only opens headers under --root.
    try:
        parts = urlsplit(uri)
        if parts.scheme != 'file' or parts.netloc or parts.query or parts.fragment:
            return None
        path = Path(unquote(parts.path, errors='strict'))
        if (path.is_relative_to(root) and '..' not in path.parts and '\x00' not in str(path)
                and path.suffix in {'.h', '.hh', '.hpp', '.hxx', '.inc', '.inl', '.ipp'}):
            return path
    except ValueError:
        return None
    return None


def read_hover_header(path):
    # Enforce the no-symlink boundary at open time, including every ancestor.
    if os.open not in os.supports_dir_fd or not all(hasattr(os, flag) for flag in ('O_DIRECTORY', 'O_NOFOLLOW')):
        return None
    directory_flags = getattr(os, 'O_PATH', os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(path.anchor, directory_flags)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(path.name, flags, dir_fd=directory)
        try:
            if stat.S_ISREG(os.fstat(fd).st_mode):
                with open(fd, encoding='utf-8', closefd=False) as source:
                    return source.read()
        finally:
            os.close(fd)
    finally:
        os.close(directory)
    return None


# Ask the configured frontend for scalar widths rather than assuming a host ABI.
SCALAR_TYPES = ('char', 'signed char', 'unsigned char', 'char8_t', 'char16_t', 'char32_t', 'wchar_t',
                'bool', 'short', 'unsigned short', 'int', 'unsigned int', 'long', 'unsigned long',
                'long long', 'unsigned long long', 'float', 'double', 'long double', '__int128',
                'unsigned __int128', 'void *')


def scalar_sizes(clangd, probe, command):
    set_probe_command(clangd, probe, command)
    source = ''.join(f'char b{i}[sizeof({ty})];\n' for i, ty in enumerate(SCALAR_TYPES) if ty != 'char8_t')
    source += '#ifdef __cpp_char8_t\nchar b3[sizeof(char8_t)];\n#endif\n'
    with open_document(clangd, probe.as_uri(), source) as doc:
        tree = clangd.call('textDocument/ast', {'textDocument': doc}) or {}
    sizes = {}
    for node in children(tree):
        var = re.fullmatch(r'b(\d+)', node.get('detail') or '')
        extent = re.fullmatch(r'char\[([1-9][0-9]*)\]', next(iter(types(node)), ''))
        if node['kind'] == 'Var' and var and extent:
            sizes[SCALAR_TYPES[int(var[1])]] = int(extent[1])
    return sizes


def analyze(root, cdb, sources, timeout, *, inspect=None, declaration_sources=None, metrics=None,
            missing_commands=None):
    """Yield per-TU trees and diagnostics for one configuration; no global index.

    If supplied, increment the caller's processes, tu_ast and header_ast counters
    after a successful launch or AST send, even if a later response fails.
    """
    path_env = os.pathsep.join(p for p in os.get_exec_path() if Path(p).is_absolute())
    binary = shutil.which('clangd', path=path_env)
    if not binary or Path(binary).resolve().is_relative_to(root):
        raise AstError('trusted clangd outside --root is not on absolute PATH entries')
    selected, skipped = commands(root, cdb, sources)
    if missing_commands is not None:
        missing_commands.update(sources.keys() - selected.keys() - skipped.keys())
    if not selected and not skipped:
        raise AstError('no CDB entries for selected source files')
    headers = set()
    if declaration_sources and selected:
        # Standalone declaration probes are comparable only when the selected TUs
        # share one sanitized C++ configuration. Never guess between different flags.
        configurations = {tuple(item['arguments'][:-1]) for item in selected.values()}
        (args,) = configurations if len(configurations) == 1 else ((),)
        for relative in sorted(declaration_sources):
            if args[-2:] != ('-x', 'c++'):
                skipped[relative] = 'no common C++ configuration for declaration probe'
                continue
            header_path = Path(relative) if Path(relative).is_absolute() else (root / relative)
            header = str(header_path)
            selected[relative] = {'directory': str(root), 'file': header, 'arguments': [*args, header]}
            headers.add(relative)
        sources = sources | declaration_sources
    for path in sorted(skipped):
        yield path, None, [skipped[path]], []
    if not selected:
        return
    with tempfile.TemporaryDirectory(prefix='lint-ast-') as scratch:
        (Path(scratch) / 'compile_commands.json').write_text(json.dumps(list(selected.values())), encoding='utf-8')
        with subprocess.Popen([str(Path(binary).resolve()), f'--compile-commands-dir={scratch}',
                               '--background-index=false', '--enable-config=false', '--pch-storage=memory',
                               '--clang-tidy=false', '--log=error'], cwd=scratch,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
            try:
                if metrics is not None:
                    metrics['processes'] += 1
                clangd = Clangd(process, timeout, metrics)
                symbols = {'hierarchicalDocumentSymbolSupport': True}
                clangd.call('initialize', {'rootUri': root.as_uri(),
                                           'capabilities': {'textDocument': {'documentSymbol': symbols}}})
                clangd.send('initialized', {})
                # Coalesce declaration paths by URI without losing the spelling each plugin requested.
                # Follow include links first; remaining declarations get standalone probes.
                # Layout hover probes instead use the requesting TU's flags.
                pending = {}
                for path in sorted(headers):
                    pending.setdefault(Path(selected[path]['file']).as_uri(), []).append(path)
                queue = deque([p] for p in sorted(selected.keys() - headers))
                scalar_cache = {}
                while queue or pending:
                    if not queue:
                        queue.append(pending.pop(min(pending)))
                    paths = queue.popleft()
                    path = paths[0]
                    uri = Path(selected[path]['file']).as_uri()
                    doc = {'uri': uri}
                    clangd.diagnostics.pop(uri, None)
                    clangd.send('textDocument/didOpen', {'textDocument': dict(doc, languageId='cpp', version=1,
                                                                             text=sources[path])})
                    metric = 'header_ast' if path in headers else 'tu_ast'
                    tree = clangd.call('textDocument/ast', {'textDocument': doc}, metric=metric)
                    errors = [d['message'] for d in clangd.diagnostics.get(uri, []) if d.get('severity') == 1]
                    if not tree or uri not in clangd.diagnostics:
                        errors.append('clangd AST or diagnostics unavailable')
                    links = clangd.call('textDocument/documentLink', {'textDocument': doc}) if tree else []
                    if not errors:
                        for link in links or ():
                            if header := pending.pop(link.get('target'), None):
                                queue.append(header)
                    if inspect is not None and not errors:
                        command = selected[path]
                        configuration = tuple(command['arguments'][:-1])

                        def lookup(method, position, *, uri=None):
                            if uri is not None and uri != doc['uri']:
                                if method != 'hover':
                                    raise AstError('only hover supports a different document')
                                header = local_header(root, uri)
                                if header is None:
                                    return None
                                try:
                                    text = read_hover_header(header)
                                except (OSError, UnicodeError):
                                    return None
                                if text is None:
                                    return None
                                set_probe_command(clangd, header, command)
                                header_uri = header.as_uri()
                                clangd.diagnostics.pop(header_uri, None)
                                with open_document(clangd, header_uri, text) as header_doc:
                                    hover = clangd.call('textDocument/hover', {'textDocument': header_doc,
                                                                              'position': position})
                                    diagnostics = clangd.diagnostics.get(header_uri)
                                    if diagnostics is None or any(d.get('severity') == 1 for d in diagnostics):
                                        return None
                                    return hover
                            if method == 'documentLink':
                                return links
                            if method == 'configuration':
                                return configuration
                            if method == 'scalarSizes':
                                if configuration not in scalar_cache:
                                    scalar_cache[configuration] = scalar_sizes(
                                        clangd, Path(scratch) / 'scalar-sizes.cc', command)
                                return dict(scalar_cache[configuration])
                            if method not in ('definition', 'hover', 'symbolInfo', 'documentSymbol', 'declaration'):
                                raise AstError(f'unsupported document lookup: {method!r}')
                            return clangd.call(f'textDocument/{method}', {'textDocument': doc, 'position': position})

                        for requested_path in paths:
                            inspect(requested_path, tree, lookup)
                    for requested_path in paths:
                        yield requested_path, tree, errors, links
                    clangd.send('textDocument/didClose', {'textDocument': doc})
                clangd.call('shutdown', None)
                clangd.send('exit', None)
                if process.wait(timeout=timeout):
                    raise AstError('clangd did not exit successfully')
            finally:
                if process.poll() is None:
                    process.kill()


def children(node):
    return node.get('children', ())


def walk(node):
    yield node
    for child in children(node):
        yield from walk(child)


def address(node):
    return (node.get('arcana', '').split() + ['', ''])[1]


def line(node):
    return node['range']['start']['line'] + 1


def types(node):
    # Clang AST's adjacent 'spelling':'canonical' pair, if desugared.
    return re.findall(r"'([^']+)'", node.get('arcana', ''))


def reference(node):
    arcana = node.get('arcana', '')
    if node.get('kind') == 'Member':
        match = re.search(r'(?:\.|->)[^ ]+ (0x[0-9a-f]+)(?: |$)', arcana)
    else:
        match = re.search(r"\b(?:Var|ParmVar|Function|CXXMethod) (0x[0-9a-f]+) '", arcana)
    return match[1] if match else None


def function(node):
    return node.get('kind') in ('Function', 'CXXMethod', 'CXXConstructor', 'CXXDestructor', 'CXXConversion')


def body(node):
    return next((c for c in children(node) if c['kind'] == 'Compound'), None)
