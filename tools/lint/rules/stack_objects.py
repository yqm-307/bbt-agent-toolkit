"""Opt-in object layout clues. Object extent is not an emitted stack-frame size."""
from math import prod
import re

from design import Check
from design_ast import SCALAR_TYPES, call_ref, children, function, source_range, types, walk

STACK_CHECKS = frozenset({'S01', 'S03'})
BYTE_TYPES = frozenset({'char', 'signed char', 'unsigned char', 'char8_t', 'std::byte'})
STD_TEMPLATE = re.compile(r'std::(?:__\w+::)*(\w+)<(.+)>\Z')
POINTER_ITERATOR = re.compile(r'(?:__gnu_cxx::__normal_iterator|std::(?:__\w+::)*__wrap_iter)<(.+)>\Z')
SMALL_HANDLES = {'shared_ptr', 'weak_ptr', 'reference_wrapper', 'basic_string_view', 'span'}
STORAGE = re.compile(r'\b(?:static|extern|tls_static|tls_dynamic)\b')
TYPE_PAIR = re.compile(r"'([^']+)'(?::'([^']+)')?")
ARRAY_TAIL = re.compile(r'((?:\[[0-9]+\])+)$')
STD_ARRAY = re.compile(r'std::(?:__\w+::)*array<(.+),\s*([0-9]+)>\Z')
SIZE = re.compile(r'^Size:\s*([1-9][0-9]*) bytes?(?:, alignment [1-9][0-9]* bytes?)?$', re.M)
UNEVALUATED = {'UnaryExprOrTypeTrait', 'CXXNoexcept', 'CXXTypeid', 'Requires'}
ALLOCATORS = {'alloca', '_alloca', '__builtin_alloca', '__builtin_alloca_with_align',
              '__builtin_alloca_with_align_and_max'}
DOMAINS = {'coroutine_reachable', 'unknown_domain', 'non_coroutine'}
THRESHOLD_NAMES = ('warn_bytes', 'regular_bytes', 'high_bytes')
THRESHOLD_OPTIONS = {f'S01.{prefix}{name}' for prefix in ('', 'unknown_', 'non_coroutine_')
                     for name in THRESHOLD_NAMES}


def position(node):
    pos = node.get('range', {}).get('start')
    return (pos['line'] + 1, pos['character'] + 1) if pos is not None else None


def cv_unqualified(ty):
    return re.sub(r'^(?:(?:const|volatile) )+|(?: (?:const|volatile))+$', '', ty)


def evaluated_sites(node, owner=None):
    kind = node['kind']
    if node.get('role') == 'type' or kind in UNEVALUATED:
        return
    if function(node):
        if ' implicit ' not in node.get('arcana', ''):
            for child in children(node):
                if child['kind'] in ('Compound', 'CXXTry') or child.get('role') == 'constructor initializer':
                    yield from evaluated_sites(child, position(node))
        return
    if kind == 'Lambda':
        for child in children(node):
            # The callable body has its own stack; captures are evaluated in the caller.
            yield from evaluated_sites(child, position(node) if child['kind'] == 'Compound' else owner)
        return
    if kind in ('CXXRecord', 'Record'):
        owner = None  # Local classes are not themselves an executing scope.
    if kind == 'Binding':
        return  # The decomposition owns the storage; binding internals are synthetic.
    if owner is not None and kind in ('Var', 'Decomposition', 'Call'):
        yield owner, node
    for child in children(node):
        yield from evaluated_sites(child, owner)


def declared_type(node):
    return next((c for c in children(node) if c.get('role') == 'type'), None)


def variable_array(type_node, resolve_alias):
    seen = set()
    while type_node and id(type_node) not in seen:
        seen.add(id(type_node))
        kind = type_node['kind']
        if kind == 'VariableArray':
            return True
        if kind in ('ConstantArray', 'Elaborated', 'Paren', 'Qualified', 'Attributed'):
            type_node = declared_type(type_node)
        elif kind in ('Typedef', 'Using'):
            type_node = resolve_alias(type_node)
        else:
            break  # Don't follow pointers, references or dependent array types.
    return False


def array_shape(ty):
    if extents := ARRAY_TAIL.search(ty):
        base = ty[:extents.start()].strip()
        # A reference or pointer to an array is not the array object itself.
        if not base.endswith(')'):
            return base, prod(map(int, re.findall(r'[0-9]+', extents[1])))
    return ty, None


class Layouts:
    def __init__(self, lookup):
        self.lookup = lookup
        self.configuration = lookup('configuration', None)
        self.records = {}
        self.scalars = None

    def element_size(self, element, type_node):
        element = cv_unqualified(element)
        if element in BYTE_TYPES:
            return 1
        if element in SCALAR_TYPES or element.endswith(' *'):
            if self.scalars is None:
                self.scalars = self.lookup('scalarSizes', None)
            return self.scalars.get('void *' if element.endswith(' *') else element)
        return self.record_size(element, type_node)

    def record_size(self, ty, type_node):
        if not type_node or any(mark in ty for mark in ('<', '>', '(', '*', '&')):
            return None
        # Only query the spelled record reference. A typedef or the primary
        # template definition does not prove the layout of an instantiation.
        refs = [n for n in walk(type_node) if n['kind'] == 'Record' and n.get('role') == 'type'
                and 'range' in n and types(n)
                and cv_unqualified(types(n)[0]).rsplit('::', 1)[-1] == ty.rsplit('::', 1)[-1]]
        if len(refs) != 1:
            return None
        end = refs[0]['range']['end']
        definitions = self.lookup('definition', dict(end, character=end['character'] - 1)) or []
        if len(definitions) != 1:
            return None
        origin = definitions[0]
        pos, uri = origin['range']['start'], origin['uri']
        key = (self.configuration, ty, uri, pos['line'], pos['character'])
        if key not in self.records:
            hover = self.lookup('hover', pos, uri=uri) or {}
            content = hover.get('contents', {}).get('value', '')
            heading, _, _ = content.partition('\n')
            match = SIZE.search(content)
            self.records[key] = (int(match[1]) if match and heading.startswith(('struct ', 'class ', 'union '))
                                 and '<' not in heading else None)
        return self.records[key]

    def measure(self, ty, type_node):
        base, extent = array_shape(ty)
        if extent is None and (container := STD_ARRAY.fullmatch(ty)):
            base, extent = container[1], int(container[2])
            if extent == 0:  # The empty specialization can have nonzero sizeof.
                return None, None
        if extent is not None:
            size = self.element_size(base, type_node)
            return (extent * size, 'verified_array_extent') if size is not None else (None, None)
        size = self.record_size(ty, type_node)
        return (size, 'clangd_hover') if size is not None else (None, None)


def template_arguments(spelling):
    # The canonical spelling elides default arguments. Only count commas at
    # the outer argument level (a pointee or element may itself be a template).
    ends, args, start = [], [], 0
    closing = dict(zip('<([{', '>)]}'))
    for i, char in enumerate(spelling):
        if char in closing:
            ends.append(closing[char])
        elif char in '>)]}':
            if not ends or ends.pop() != char:
                return ()
        elif char == ',' and not ends:
            args.append(spelling[start:i].strip())
            start = i + 1
    return (*args, spelling[start:].strip()) if not ends else ()


def small_std_object(ty):
    if match := STD_TEMPLATE.fullmatch(ty):
        name, spelling = match.groups()
        if name in SMALL_HANDLES:
            return True  # No deleter, allocator or iterator is stored inline.
        if name in ('unique_ptr', 'vector', 'basic_string'):
            return len(template_arguments(spelling)) == 1
    if match := POINTER_ITERATOR.fullmatch(ty):
        args = template_arguments(match[1])
        return bool(args and args[0].endswith(' *'))  # Known pointer-backed implementation types.
    return False


def small_object(ty, type_node):
    base, extent = array_shape(ty)
    if extent is not None:
        return False
    if (type_node and type_node['kind'] in ('Pointer', 'MemberPointer', 'LValueReference', 'RValueReference', 'Enum')):
        return True
    return (base.endswith(('*', '&')) or re.match(r'[^<()]*\([^)]*[*&][^)]*\)', base) is not None
            or base in SCALAR_TYPES or base in BYTE_TYPES or base == 'std::nullptr_t'
            or base.startswith('(lambda at ')
            or small_std_object(base))


def variable_site(text, node, match):
    # VarDecl prints the identifier's location after the declaration range.
    # Trust it only when it actually points at the spelled identifier.
    line, col = position(node)
    span = node['range']
    prefix = node['arcana'][:match.start()]
    loc = re.search(r'> (?:(?:\S+:|line:)([0-9]+):|col:)([0-9]+)\b[^>]*$', prefix)
    if loc:
        n, c = int(loc[1]) if loc[1] else span['end']['line'] + 1, int(loc[2])
        start = dict(line=n - 1, character=c - 1)
        end = dict(line=n - 1, character=c - 1 + len(node['detail'].encode('utf-16-le')) // 2)
        try:
            if source_range(text, dict(start=start, end=end)) == node['detail']:
                return n, c
        except (IndexError, UnicodeError):
            pass
    return line, col


def is_stack_allocator(ref, call, lookup):
    name, arc = ref.get('detail'), ref.get('arcana', '')
    if name not in ALLOCATORS or ' Function ' not in arc:
        return False
    # Clang marks the resolved builtin even when a macro hides the callee's
    # source range. A namespaced C++ function with the same name has no marker.
    if "'<builtin fn type>' Function " in arc:
        return True
    if name not in ('alloca', '_alloca'):
        return False
    span = ref.get('range')
    if span:
        end = span['end']
        pos = dict(end, character=end['character'] - 1)
    else:
        pos = call['range']['start']
    return any(item.get('usr') == f'c:@F@{name}' for item in lookup('symbolInfo', pos) or ())


def inspect(ctx, path, tree, lookup):
    if not ctx.checks & STACK_CHECKS:
        return
    layouts = Layouts(lookup) if 'S01' in ctx.checks else None
    rows = ctx.state.setdefault('stack_sites', [])
    text = ctx.sources[path]
    alias_types = None

    def resolve_alias(ref):
        nonlocal alias_types
        if 'range' not in ref:
            return None
        if alias_types is None:
            alias_types = {variable_site(text, decl, match): declared_type(decl) for decl in walk(tree)
                           if decl['kind'] in ('Typedef', 'TypeAlias') and decl.get('role') == 'declaration'
                           and decl.get('detail') and 'range' in decl
                           and (match := TYPE_PAIR.search(decl.get('arcana', '')))}
        end = ref['range']['end']
        definitions = lookup('definition', dict(end, character=end['character'] - 1)) or ()
        if len(definitions) == 1 and definitions[0]['uri'] == (ctx.root / path).as_uri():
            return alias_types.get(position(definitions[0]))
        return None

    for owner, node in evaluated_sites(tree):
        if (site := position(node)) is None:
            continue
        if node['kind'] == 'Call':
            if 'S03' in ctx.checks and (ref := call_ref(node)) and is_stack_allocator(ref, node, lookup):
                rows.append(('S03', path, owner, site, ref['detail'], dict(allocation='alloca')))
            continue
        name, arc = node.get('detail'), node.get('arcana', '')
        if not name or not (match := TYPE_PAIR.search(arc)) or STORAGE.search(arc[match.end():]):
            continue
        ty = match[1]
        canonical = cv_unqualified(match[2] or ty)
        type_node = declared_type(node)
        site = variable_site(text, node, match)
        if '[' in canonical and variable_array(type_node, resolve_alias):
            if 'S03' in ctx.checks:
                rows.append(('S03', path, owner, site, name, dict(allocation='variable-length array', type=ty)))
        elif layouts is not None and not small_object(canonical, type_node):
            if node['kind'] == 'Decomposition':
                # A directly spelled initializer type can prove the whole
                # backing object's layout, never the individual binding types.
                init = next((c for c in children(node) if c['kind'] in ('CXXTemporaryObject', 'CXXFunctionalCast')), None)
                if init is not None:
                    type_node = declared_type(init)
            size, evidence = layouts.measure(canonical, type_node)
            rows.append(('S01', path, owner, site, name, dict(type=ty, size_bytes=size,
                                                              size_evidence=evidence or 'unknown')))


def thresholds(options, prefix='', defaults=(512, 1024, 2048)):
    values = []
    for name, default in zip(THRESHOLD_NAMES, defaults):
        name = f'S01.{prefix}{name}'
        previous = values[-1] if values else 1
        value = options.get(name, default)
        if value < previous:
            raise ValueError(f'{name} must not be smaller than the preceding threshold')
        values.append(value)
    return values


def s01_cutoffs(options):
    for name in options:
        if name.startswith('S01.') and name not in THRESHOLD_OPTIONS:
            raise ValueError(f'unknown S01 option: {name}')
    base = thresholds(options)
    return {'coroutine_reachable': base,
            'unknown_domain': thresholds(options, 'unknown_', base),
            'non_coroutine': thresholds(options, 'non_coroutine_', base)}


def run(ctx, result):
    rule = result.check.source_ref
    view = ctx.shared.get('stack_domain', {})
    cutoffs = {}
    if rule == 'S01':
        cutoffs = s01_cutoffs(ctx.options)
        result.provenance['known_layout_objects'] = 0
    for kind, path, owner, (line, column), name, evidence in ctx.state.get('stack_sites', ()):
        if kind != rule:
            continue
        domain = view.get((path, *owner), 'unknown_domain')
        if domain not in DOMAINS:
            domain = 'unknown_domain'
        facts = dict(evidence, stack_domain=domain, column=column)
        if rule == 'S03':
            result.add(path, line, name, f"{name}: dynamic stack allocation ({facts['allocation']})", facts)
            continue
        size = facts['size_bytes']
        if size is None:
            why = ('没有可信的类型布局' if ctx.lang == 'zh' else 'no trustworthy type layout')
            result.gap('STACK_LAYOUT_UNKNOWN', f"{path}:{line}:{column}: {name} ({facts['type']}): {why}")
            continue
        result.provenance['known_layout_objects'] += 1
        warn, regular, high = cutoffs[domain]
        if size >= warn:
            facts['priority'] = 'high' if size >= high else 'regular' if size >= regular else 'low'
            result.add(path, line, name, f"{name} ({facts['type']}): {size} bytes "
                       f"({facts['priority']}, {facts['size_evidence']}, {domain})", facts)


def object_guidance(zh):
    if zh:
        return dict(title='减少同时存活的自动存储', why='局部对象可能增加当前执行栈的峰值。',
                    bad_example='Buffer copy = source;', caveats='对象大小不是编译后的栈帧大小；请按构建配置对照 .su。',
                    solutions=[dict(intent='优先删除复制或缩短作用域', advice='只借用所需数据；先核对其生命周期。',
                                    example='const Buffer& view = source;'),
                               dict(intent='仍需独立大存储时改用堆', advice='用堆容器或原地构造，避免大型栈临时对象。',
                                    example='auto p = std::make_unique<Buffer>(args);')])
    return dict(title='Reduce simultaneous automatic storage', why='Local objects can raise peak stack usage.',
                bad_example='Buffer copy = source;', caveats='Object size is not frame size; check .su for each build.',
                solutions=[dict(intent='Avoid copies or shorten the scope', advice='Borrow only with a valid lifetime.',
                                example='const Buffer& view = source;'),
                           dict(intent='Move necessary independent storage to the heap',
                                advice='Prefer a heap container or direct construction, without a large temporary.',
                                example='auto p = std::make_unique<Buffer>(args);')])


def dynamic_guidance(zh):
    return dict(title='移除动态栈分配' if zh else 'Remove dynamic stack allocation',
                why='实际用量取决于运行时参数。' if zh else 'Actual consumption depends on a runtime value.',
                bad_example='char scratch[n];',
                solutions=[dict(intent='使用受限的堆缓冲区' if zh else 'Use a bounded heap buffer',
                                advice='先检查长度上限。' if zh else 'Validate the size limit first.',
                                example='std::vector<char> scratch(checked_size);')],
                caveats='堆分配也可能失败。' if zh else 'Heap allocation can also fail.')


CHECKS = [Check('S01', 'large-auto-object', 'clue', run, missing_codes=('STACK_LAYOUT_UNKNOWN',),
                guidance=object_guidance, opt_in=True, uses_shared=True, gap_ref='S07'),
          Check('S03', 'dynamic-stack-allocation', 'clue', run,
                guidance=dynamic_guidance, opt_in=True, uses_shared=True)]
