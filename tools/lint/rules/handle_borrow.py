"""Clues for local vector iterators and unique_ptr borrows."""
# Source: bbtools-pub tools/lint/rules/_design/handle_borrow.py.
import re

from borrow import scan, unwrap, variable
from design import Check
from design_ast import call_ref, children, types


_VECTOR = re.compile(r'std::(?:__\w+::)*vector<(?!bool\s*[,>]).+>')
_UNIQUE_PTR = re.compile(r'std::(?:__\w+::)*unique_ptr<.+>')
_POINTER = re.compile(r'(?<!:)\*(?:\s*(?:const|volatile))*$')


def _type(node):
    # Prefer the desugared type, including for aliases used as template arguments.
    return (types(node) or [''])[-1]


def _initializer(node):
    parts = children(node)
    if not parts or parts[-1].get('role') != 'expression':
        return None
    expr = parts[-1]
    while len(parts := children(expr)) == 1:
        kind = expr['kind']
        if not (kind in ('Paren', 'ExprWithCleanups', 'CXXBindTemporary')
                or (kind == 'ImplicitCast' and expr.get('detail') == 'NoOp')
                or (kind == 'InitList' and _type(expr) == _type(parts[0]))):
            break
        expr = parts[0]
    return expr


def _member_owner(node, methods):
    if node['kind'] == 'CXXMemberCall' and (callee := call_ref(node)):
        if callee['kind'] == 'Member' and callee.get('detail') in methods and children(callee):
            return variable(children(callee)[0])
    return None


class VectorIteratorBorrow:
    include_operation = True
    rebindable = True
    message = ('{facts[operation]} at line {facts[change][line]} may invalidate iterator {symbol}. '
               'Copy the value first or locate the element again if it still exists.')

    @staticmethod
    def owner(node):
        return _VECTOR.fullmatch(_type(node)) is not None

    @staticmethod
    def borrow(node):
        if not _type(node).endswith('&') and (expr := _initializer(node)):
            # begin() can construct a const_iterator. Do not follow arbitrary converting constructors.
            if any(re.fullmatch(r'(?:const )?std::(?:__\w+::)*vector<.+>::const_iterator', t) for t in types(node)):
                expr = unwrap(expr)
                if expr['kind'] == 'CXXConstruct' and len(children(expr)) == 1:
                    expr = unwrap(children(expr)[0])
            return _member_owner(expr, ('begin', 'cbegin'))
        return None

    @staticmethod
    def change(node):
        return _member_owner(node, ('push_back', 'emplace_back', 'clear', 'reserve', 'resize', 'erase'))


class UniqueResetBorrow:
    include_operation = True
    rebindable = True
    message = ('{facts[operation]} at line {facts[change][line]} may invalidate borrow {symbol}. '
               'Finish using it or copy the needed value before reset.')

    @staticmethod
    def owner(node):
        return _UNIQUE_PTR.fullmatch(_type(node)) is not None

    @staticmethod
    def borrow(node):
        expr = _initializer(node)
        if expr is None:
            return None
        declared = _type(node)
        if _POINTER.search(declared):
            expr = unwrap(expr)
            if _POINTER.search(_type(expr)):
                return _member_owner(expr, ('get',))
        elif declared.endswith('&') and not declared.endswith('&&'):
            # Skip lvalue base conversions, but do not unwrap lifetime-extending temporaries.
            while expr['kind'] == 'ImplicitCast' and expr.get('detail') in ('DerivedToBase', 'UncheckedDerivedToBase'):
                expr = children(expr)[0]
            if expr['kind'] == 'CXXOperatorCall' and len(children(expr)) == 2:
                callee = call_ref(expr)
                if callee and callee.get('detail') == 'operator*' and ' CXXMethod ' in callee.get('arcana', ''):
                    return variable(children(expr)[1])
        return None

    @staticmethod
    def change(node):
        return _member_owner(node, ('reset',))


def run_vector(ctx, result):
    scan(ctx, result, VectorIteratorBorrow)


def run_unique(ctx, result):
    scan(ctx, result, UniqueResetBorrow)


def vector_guidance(zh):
    start = 'std::vector<int> v{1, 2};\n'
    change = 'v.erase(v.cbegin());\n'
    return dict(
        title='修改 vector 后仍使用旧迭代器' if zh else 'Iterator used after a vector change',
        why=('扩容可能使旧迭代器失效；缩小、清空或擦除也可能使其失效。下例擦除了首元素。' if zh else
             'Reallocation may invalidate old iterators. Shrinking, clearing or erasing may also invalidate them. '
             'This example erases the first element.'),
        bad_example=start + 'auto it = v.begin();\n' + change + 'return *it;',
        solutions=[
            dict(intent='保留原值' if zh else 'Keep the old value',
                 advice='修改前复制元素，而不是复制迭代器。' if zh else
                 'Copy the element, not the iterator, before changing the vector.',
                 example=start + 'auto saved = *v.cbegin();\n' + change + 'return saved;'),
            dict(intent='读取修改后的首元素' if zh else 'Read the current first element',
                 advice='修改后检查容器非空，再取得新迭代器。' if zh else
                 'Check that the vector is not empty before taking a new iterator.',
                 example=start + change + 'if (v.empty()) return -1;\nauto it = v.cbegin();\nreturn *it;')],
        caveats=('本检查不推断容量或擦除位置。复制有成本且要求元素可复制。新首元素不一定是原元素；已删除的元素不能重取。' if zh else
                 'This check does not infer capacity or the erase position. Copying has a cost and requires a copyable '
                 'element. The current first element may differ; an erased element cannot be reacquired.'))


def unique_guidance(zh):
    start = 'auto p = std::make_unique<int>(1);\n'
    return dict(
        title='reset 后仍使用旧借用' if zh else 'Borrow used after unique_ptr::reset',
        why=('reset 通过删除器释放原对象；默认删除器会销毁它。get() 得到的指针和 *p 绑定的引用均不会改指新对象。' if zh else
             'reset releases the old object through its deleter; the default deleter destroys it. '
             'Pointers from get() and references bound to *p do not follow the replacement.'),
        bad_example=start + 'auto* raw = p.get();\np.reset();\nreturn *raw;',
        solutions=[
            dict(intent='保留原值' if zh else 'Keep the old value',
                 advice='reset 前复制对象，而不是复制指针。' if zh else 'Copy the object, not the pointer, before reset.',
                 example=start + 'auto saved = *p;\np.reset();\nreturn saved;'),
            dict(intent='读取替换后的对象' if zh else 'Read the replacement object',
                 advice='reset 后检查所有者非空，再借用当前对象。' if zh else
                 'Check that the owner is non-null after reset, then borrow the current object.',
                 example=start + 'p.reset(new int(2));\nif (!p) return -1;\nauto* raw = p.get();\nreturn *raw;')],
        caveats=('无参 reset 会置空所有者。复制有成本且要求对象可复制；若要保留同一对象，必须让其所有者活得更久。' if zh else
                 'A parameterless reset leaves the owner empty. Copying has a cost and requires a copyable object. '
                 'To keep the same object, extend its owning lifetime instead.'))


CHECKS = [
    Check('I01', 'vector-iterator-borrow', 'clue', run_vector, missing_codes=('BORROW_FLOW',), guidance=vector_guidance),
    Check('U01', 'unique-reset-borrow', 'clue', run_unique, missing_codes=('BORROW_FLOW',), guidance=unique_guidance),
]
