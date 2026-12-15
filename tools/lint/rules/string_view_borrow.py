"""Direct string views used after changes to their owning strings."""
# Source: bbtools-pub tools/lint/rules/_design/string_view_borrow.py.
import re

from borrow import scan, unwrap, variable
from design import Check
from design_ast import call_ref, children, types


STRING = re.compile(r'std::(?:__\w+::)*(?:string|basic_string<char>)')
STRING_VIEW = re.compile(r'(?:const )?std::(?:__\w+::)*(?:string_view|basic_string_view<char>)')


class StringViewBorrow:
    rebindable = True
    message = ('{symbol} borrows a string (owner line {facts[owner][line]}, view line {facts[borrow][line]}). '
               'Appending with += at line {facts[change][line]} may invalidate the view; '
               'copy the string first or recreate the view after the change.')

    @staticmethod
    def owner(node):
        return any(STRING.fullmatch(t) for t in types(node))

    @staticmethod
    def borrow(node):
        if not children(node) or not any(STRING_VIEW.fullmatch(t) for t in types(node)):
            return None
        # Direct initialization from the string uses its conversion operator, not a view copy.
        expr = unwrap(children(node)[-1])
        callee = call_ref(expr)
        if (callee and callee['kind'] == 'Member' and callee.get('detail') == 'operator basic_string_view'
                and children(callee)):
            return variable(children(callee)[0])
        return None

    @staticmethod
    def change(node):
        if node['kind'] != 'CXXOperatorCall' or len(children(node)) != 3:
            return None
        callee = call_ref(node)
        if callee and callee.get('detail') == 'operator+=':
            return variable(children(node)[1])
        return None


class StringStorageBorrow(StringViewBorrow):
    include_operation = True
    message = ('{symbol} borrows a string (owner line {facts[owner][line]}, view line {facts[borrow][line]}). '
               '{facts[operation]} at line {facts[change][line]} may invalidate the view; '
               'copy the string first or recreate the view after the change.')

    @staticmethod
    def change(node):
        callee = call_ref(node)
        if not callee:
            return None
        operation = callee.get('detail')
        if node['kind'] == 'CXXOperatorCall' and operation == 'operator=' and len(children(node)) == 3:
            # The destination identifies the owner, regardless of the assignment overload.
            return variable(children(node)[1])
        if (node['kind'] == 'CXXMemberCall' and callee['kind'] == 'Member' and children(callee)
                and operation in ('assign', 'append', 'push_back', 'clear', 'resize', 'reserve')):
            return variable(children(callee)[0])
        return None


def run(ctx, result):
    scan(ctx, result, StringViewBorrow)


def run_storage(ctx, result):
    scan(ctx, result, StringStorageBorrow)


def view_guidance(zh, title, why, change):
    start = 'std::string s = "old";\n'
    view = 'std::string_view sv = s;\n'
    return dict(
        title=title, why=why,
        bad_example=start + view + change + 'return sv[0];',
        solutions=[
            dict(intent='保留原内容' if zh else 'Keep the old contents',
                 advice=('修改前复制字符串，而不是复制视图。' if zh else
                         'Copy the string, not the view, before the change.'),
                 example=start + 'std::string saved = s;\n' + change + 'return saved[0];'),
            dict(intent='读取新内容' if zh else 'Read the new contents',
                 advice=('修改后重新取视图，访问前检查长度。' if zh else
                         'Recreate the view after the change and check its length before indexing.'),
                 example=start + change + view + 'if (sv.empty()) return -1;\nreturn sv[0];')],
        caveats=('复制字符串可能分配内存。string_view 不延长字符串的生命周期。' if zh else
                 'Copying a string may allocate. A string_view does not extend the lifetime of the string.'))


def append_guidance(zh):
    return view_guidance(
        zh, '追加字符串后仍使用旧视图' if zh else 'View used after string append',
        ('+= 可能重新分配字符存储。旧视图既不会跟随新地址，也不会自动扩展。' if zh else
         '+= may reallocate the character buffer. The view neither follows a new address nor grows automatically.'),
        's += " more";\n')


def storage_guidance(zh):
    return view_guidance(
        zh, '修改字符串后仍使用旧视图' if zh else 'View used after a string change',
        ('赋值、assign、append、push_back、reserve 可能改变存储；resize 可能缩短内容，clear 后内容为空。下例演示赋值。' if zh else
         'Assignment, assign, append, push_back and reserve may change storage. resize may shorten the string; '
         'clear empties it. Example: assignment.'),
        's = "new";\n')


CHECKS = [
    Check('B22', 'string-view-invalidation', 'clue', run, missing_codes=('BORROW_FLOW',), guidance=append_guidance),
    Check('S19', 'string-storage-borrow', 'clue', run_storage, missing_codes=('BORROW_FLOW',), guidance=storage_guidance),
]
