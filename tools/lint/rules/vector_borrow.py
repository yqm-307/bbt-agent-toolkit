"""Clues for direct references into local vector elements."""
# Source: bbtools-pub tools/lint/rules/_design/vector_borrow.py.
import re
from typing import ClassVar

from borrow import scan, variable
from design import Check
from design_ast import call_ref, children, types


class _VectorElementBorrow:
    wrappers = ('Paren',)
    accessors: ClassVar[tuple[str, ...]]
    operations: ClassVar[tuple[str, ...]]

    @staticmethod
    def owner(node):
        return any(re.match(r'std::(?:__\w+::)?vector<(?!bool\b)', t) for t in types(node))

    @classmethod
    def borrow(cls, node):
        if not children(node) or not any(t.endswith(' &') for t in types(node)):
            return None
        # A converting reference can instead extend the lifetime of a separate temporary.
        expr = children(node)[-1]
        while expr['kind'] in cls.wrappers or (expr['kind'] == 'ImplicitCast' and 'NoOp' in expr.get('arcana', '')):
            expr = children(expr)[0]
        callee = call_ref(expr)
        if not callee or (accessor := callee.get('detail')) not in cls.accessors:
            return None
        if accessor == 'operator[]':
            return variable(children(expr)[1]) if len(children(expr)) == 3 else None
        return variable(children(callee)[0]) if children(callee) else None

    @classmethod
    def change(cls, node):
        callee = call_ref(node)
        if callee and callee.get('detail') in cls.operations and children(callee):
            return variable(children(callee)[0])
        return None


class VectorBorrow(_VectorElementBorrow):
    accessors = ('operator[]', 'front')
    operations = ('push_back',)
    message = ('{symbol} borrows a vector (owner line {facts[owner][line]}, reference line {facts[borrow][line]}). '
               'push_back at line {facts[change][line]} may reallocate storage; copy the value first '
               'or reacquire the reference after the change.')


class VectorPopBorrow(_VectorElementBorrow):
    accessors = ('back',)
    operations = ('pop_back',)
    include_operation = True
    message = ('{symbol} borrows the last vector element (owner line {facts[owner][line]}, '
               'reference line {facts[borrow][line]}). {facts[operation]} at line {facts[change][line]} '
               'may leave the reference dangling; copy the value first, or confirm the element you need still '
               'exists before taking a new reference.')


class VectorStorageBorrow(_VectorElementBorrow):
    accessors = ('operator[]', 'front', 'back')
    operations = ('resize', 'reserve', 'clear')
    include_operation = True
    message = ('{symbol} borrows a vector element (owner line {facts[owner][line]}, '
               'reference line {facts[borrow][line]}). {facts[operation]} at line {facts[change][line]} '
               'may invalidate the reference; copy the value first, or confirm the element still exists '
               'before taking a new reference.')


class _VectorAppendBorrow(_VectorElementBorrow):
    wrappers = ('Paren', 'ExprWithCleanups')
    include_operation = True
    message = ('{facts[operation]} at line {facts[change][line]} may reallocate storage and invalidate {symbol}. '
               'Copy the element first or reacquire it after appending.')

    @staticmethod
    def owner(node):
        return any(re.fullmatch(r'std::(?:__\w+::)*vector<(?!bool\b).+>', t) for t in types(node))


class VectorEmplaceBorrow(_VectorAppendBorrow):
    accessors = ('operator[]', 'front', 'back', 'at')
    operations = ('emplace_back',)


class VectorEmplaceResultBorrow(_VectorAppendBorrow):
    accessors = ('emplace_back',)
    operations = ('push_back', 'emplace_back')


class VectorPushBorrow(_VectorAppendBorrow):
    accessors = ('back', 'at')
    operations = ('push_back',)


def run(ctx, result):
    scan(ctx, result, VectorBorrow)


def run_pop(ctx, result):
    scan(ctx, result, VectorPopBorrow)


def run_storage(ctx, result):
    scan(ctx, result, VectorStorageBorrow)


def run_emplace(ctx, result):
    scan(ctx, result, VectorEmplaceBorrow)


def run_emplace_result(ctx, result):
    scan(ctx, result, VectorEmplaceResultBorrow)


def run_push(ctx, result):
    scan(ctx, result, VectorPushBorrow)


def push_guidance(zh):
    return dict(
        title='追加元素后仍使用旧引用' if zh else 'Reference used after push_back',
        why=('push_back 可能重新分配存储，旧引用不会跟着元素移动。' if zh else
             'push_back may reallocate storage. An old reference does not follow the relocated element.'),
        bad_example='std::vector<int> v{1};\nauto& x = v.front();\nv.push_back(2);\nreturn x;',
        solutions=[
            dict(intent='保留原值' if zh else 'Keep the old value',
                 advice='追加前按值复制。' if zh else 'Copy before appending.',
                 example='std::vector<int> v{1};\nauto x = v.front();\nv.push_back(2);\nreturn x;'),
            dict(intent='访问修改后的元素' if zh else 'Read the current element',
                 advice='追加后重新取引用。' if zh else 'Reacquire the reference after appending.',
                 example='std::vector<int> v{1};\nv.push_back(2);\nauto& x = v.front();\nreturn x;')],
        caveats=('复制有成本，且不适用于不可复制类型。此检查不推断容量，提前 reserve 也会提示。' if zh else
                 'Copies may be costly or unavailable. This check does not infer capacity, even after reserve.'))


def storage_guidance(zh):
    return dict(
        title='调整 vector 后仍使用旧引用' if zh else 'Reference used after changing vector storage',
        why=('reserve 可能重新分配存储；resize 还可能移除元素；clear 销毁全部元素。下例以 resize 为例。' if zh else
             'reserve may reallocate; resize may also remove elements. clear destroys all elements. Example: resize.'),
        bad_example='std::vector<int> v{1};\nauto& x = v[0];\nv.resize(100);\nreturn x;',
        solutions=[
            dict(intent='保留原值' if zh else 'Keep the old value',
                 advice='调整前复制所需元素。' if zh else 'Copy the element before the change.',
                 example='std::vector<int> v{1};\nauto x = v[0];\nv.resize(100);\nreturn x;'),
            dict(intent='读取调整后的值' if zh else 'Read the current value',
                 advice='确认目标仍存在后重新取引用。' if zh else 'Check the element still exists before reacquiring it.',
                 example='std::vector<int> v{1};\nv.resize(100);\nif (v.empty()) return -1;\nauto& x = v[0];\nreturn x;')],
        caveats=('不推断实际容量。clear 后没有元素可取；复制前考虑成本和类型是否可复制。' if zh else
                 'Capacity is not inferred. No elements remain after clear. Consider copy cost and copyability.'))


def pop_guidance(zh):
    return dict(
        title='末元素移除后仍使用旧引用' if zh else 'Reference used after pop_back',
        why=('pop_back 销毁当前末元素。若引用指向它，即使容量不变，引用也会失效。' if zh else
             'pop_back destroys the last element. References to that element expire even if capacity stays unchanged.'),
        bad_example='std::vector<int> v{1};\nauto& x = v.back();\nv.pop_back();\nreturn x;',
        solutions=[dict(intent='保留被移除的值' if zh else 'Keep the removed value',
                        advice='在移除前复制元素。' if zh else 'Copy the element before removal.',
                        example='std::vector<int> v{1};\nauto x = v.back();\nv.pop_back();\nreturn x;')],
        caveats=('移除后容器可能为空。复制有成本；不可复制的元素需先确认能否转移所有权。' if zh else
                 'The vector may now be empty. Copies cost work; for noncopyable elements check whether ownership can move.'))


def append_guidance(zh, operation, accessor):
    start = 'std::vector<int> v{1};\n'
    change = f'v.{operation}(2);\n'
    return dict(
        title=f'{operation} 后仍使用旧引用' if zh else f'Reference used after {operation}',
        why=(f'{operation} 可能重新分配存储，使旧元素引用失效。' if zh else
             f'{operation} may reallocate storage and invalidate references to existing elements.'),
        bad_example=start + f'auto& x = {accessor};\n' + change + 'return x;',
        solutions=[
            dict(intent='保留原值' if zh else 'Keep the old value',
                 advice='追加前复制元素。' if zh else 'Copy the element before appending.',
                 example=start + f'auto x = {accessor};\n' + change + 'return x;'),
            dict(intent='继续访问原元素' if zh else 'Read the same element after appending',
                 advice=('追加后按原索引重新取引用；back() 会指向新末元素。' if zh else
                         'Reacquire the reference at the original index; back() selects the new last element.'),
                 example=start + change + f'auto& x = {accessor};\n' + 'return x;')],
        caveats=('复制有成本，且不适用于不可复制类型。此检查不推断容量，提前 reserve 也会提示。' if zh else
                 'Copies may be costly or unavailable. This check does not infer capacity, even after reserve.'))


def emplace_guidance(zh):
    return append_guidance(zh, 'emplace_back', 'v[0]')


def emplace_result_guidance(zh):
    start = 'std::vector<int> v;\n'
    change = 'v.emplace_back(2);\n'
    return dict(
        title='再次追加后仍使用 emplace_back 返回的引用' if zh else 'Using an emplace_back result after another append',
        why=('第一次 emplace_back 返回新元素的引用。后续 push_back 或 emplace_back 可能扩容，使引用失效。下例演示后者。' if zh else
             'The first emplace_back returns a reference. A later push_back or emplace_back may reallocate and invalidate it. The example shows emplace_back.'),
        bad_example=start + 'auto& x = v.emplace_back(1);\n' + change + 'return x;',
        solutions=[
            dict(intent='保留原值' if zh else 'Keep the original value',
                 advice='按值复制第一次插入的元素。' if zh else 'Copy the first inserted element by value.',
                 example=start + 'auto x = v.emplace_back(1);\n' + change + 'return x;'),
            dict(intent='继续访问原元素' if zh else 'Read the same element after appending',
                 advice='记录插入位置，追加后按原下标重新取引用。' if zh else 'Save the insertion index and reacquire the reference after appending.',
                 example=start + 'auto i = v.size();\nv.emplace_back(1);\n' + change + 'auto& x = v.at(i);\nreturn x;')],
        caveats=('复制有成本，且要求元素可复制。仅在原下标仍对应目标元素时重取；back() 指向新末元素。' if zh else
                 'Copying costs work and requires a copyable element. The index must still identify the element; back() selects the new last element.'))


def push_back_guidance(zh):
    return append_guidance(zh, 'push_back', 'v.at(0)')


CHECKS = [
    Check('B01', 'vector-borrow-invalidation', 'clue', run, missing_codes=('BORROW_FLOW',), guidance=push_guidance),
    Check('B06', 'vector-pop-borrow', 'clue', run_pop, missing_codes=('BORROW_FLOW',), guidance=pop_guidance),
    Check('V02', 'vector-storage-borrow', 'clue', run_storage, missing_codes=('BORROW_FLOW',), guidance=storage_guidance),
    Check('V03', 'vector-emplace-borrow', 'clue', run_emplace, missing_codes=('BORROW_FLOW',), guidance=emplace_guidance),
    Check('V04', 'vector-emplace-result-borrow', 'clue', run_emplace_result, missing_codes=('BORROW_FLOW',), guidance=emplace_result_guidance),
    Check('V05', 'vector-push-borrow', 'clue', run_push, missing_codes=('BORROW_FLOW',), guidance=push_back_guidance),
]
