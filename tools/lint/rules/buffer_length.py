"""Compare local string identities at a standard narrow stream write."""
# Source: bbtools-pub tools/lint/rules/_design/buffer_length.py.
import re

from borrow import expressions, safety_trees, unwrap, variable
from design import Check
from design_ast import address, body, call_ref, children, function, line, location, types, walk


STRING = re.compile(r'(?:const )?std::(?:__\w+::)*(?:string|basic_string<char>)')
STREAM = re.compile(r'std::(?:__\w+::)*(?:ostream|basic_ostream<char>)')


def receiver(call, method, arity):
    if call['kind'] != 'CXXMemberCall' or len(children(call)) != arity + 1:
        return None
    member = call_ref(call)
    if member and member.get('detail') == method and children(member):
        return children(member)[0]
    return None


def source(arg, method, strings):
    obj = receiver(unwrap(arg), method, 0)
    return strings.get(variable(obj)) if obj else None


def check_body(path, block, result):
    strings = {}
    for node in expressions(block):
        if node['kind'] == 'Var' and any(STRING.fullmatch(t) for t in types(node)):
            strings[address(node)] = node
        stream = receiver(node, 'write', 2)
        if not stream or not any(STREAM.fullmatch(t) for t in types(stream)):
            continue
        _, data, size = children(node)
        buf = source(data, 'data', strings)
        length = source(size, 'size', strings)
        if not buf or not length:
            continue
        result.provenance['compared_writes'] += 1
        if buf is length:
            continue
        if any('range' not in point for point in (data, size, node)):
            result.gap('NO_AST', f'{path}: missing write evidence location')
            continue
        a, b = buf['detail'], length['detail']
        facts = dict(buffer=location(path, data), length=location(path, size), use=location(path, node),
                     buffer_name=a, length_name=b)
        result.add(path, line(node), a, f'write uses {a}.data() with {b}.size(); this may overread or truncate. '
                   'Take data and size from the same string.', facts)


def run(ctx, result):
    result.provenance['compared_writes'] = 0
    for path, tree in safety_trees(ctx, result):
        for node in walk(tree):
            if function(node) and (block := body(node)):
                check_body(path, block, result)


def guidance(zh):
    setup = 'std::ostringstream out;\nstd::string a = "a", b = "long";\n'
    return dict(
        title='写入的数据和长度来自不同字符串' if zh else 'Mismatched string and write length',
        why='write 按字节数读取，另一字符串的长度可能过大或过小。' if zh else
            'write reads the requested byte count. Another string may be longer or shorter.',
        bad_example=setup + 'out.write(a.data(), b.size());\nreturn 0;',
        solutions=[dict(intent='完整写入 a' if zh else 'Write all of a',
                        advice='用 a 自身的字节数。' if zh else 'Use the byte count of a.',
                        example=setup + 'out.write(a.data(), a.size());\nreturn 0;'),
                   dict(intent='完整写入 b' if zh else 'Write all of b',
                        advice='改用 b 的数据地址。' if zh else 'Use the data pointer of b.',
                        example=setup + 'out.write(b.data(), b.size());\nreturn 0;')],
        caveats='来源不同不代表一定越界。若只写前缀，请核对可读范围及 streamsize 上限。' if zh else
                'Different origins do not prove an overread. For a prefix, verify bounds and streamsize limits.')


CHECKS = [Check('L01', 'buffer-length-origin', 'clue', run, guidance=guidance)]
