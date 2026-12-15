"""Local, straight-line borrow evidence over the existing clangd tree."""
# Source: bbtools-pub tools/lint/core/borrow.py.
from dataclasses import dataclass

from design_ast import address, body, call_ref, children, function, line, location, reference, types, walk


def unwrap(node):
    while node['kind'] in ('ImplicitCast', 'Paren', 'ExprWithCleanups', 'MaterializeTemporary',
                           'CXXBindTemporary') and len(children(node)) == 1:
        node = children(node)[0]
    return node


def variable(node):
    node = unwrap(node)
    return reference(node) if node['kind'] == 'DeclRef' else None


def assignment_target(node):
    if node['kind'] == 'BinaryOperator' and node.get('detail') == '=':
        return variable(children(node)[0])
    if node['kind'] == 'CXXOperatorCall' and (call_ref(node) or {}).get('detail') == 'operator=':
        return variable(children(node)[1])
    return None


def expressions(node, *, rhs_first=False):
    if node['kind'] in ('CXXRecord', 'Record', 'UnaryExprOrTypeTrait', 'CXXNoexcept') or node.get('role') == 'type':
        return
    parts = children(node)
    # C++17 assignment: consume the old value on the right before rebinding the left.
    if rhs_first and assignment_target(node):
        yield from expressions(parts[-1], rhs_first=True)
        parts = parts[:-1]
    yield node
    for child in parts:
        yield from expressions(child, rhs_first=rhs_first)


@dataclass
class Loan:
    owner: dict | None
    borrow: dict
    change: dict | None = None


class BorrowScan:
    def __init__(self, path, result, policy):
        self.path = path
        self.result = result
        self.policy = policy

    def gap(self, node):
        row = line(node) if 'range' in node else '?'
        self.result.gap('BORROW_FLOW', f'{self.path}:{row}: unsupported borrow flow')

    def report(self, loan, use):
        points = dict(owner=loan.owner, borrow=loan.borrow, change=loan.change, use=use)
        if any('range' not in point for point in points.values()):
            self.gap(use)
            return
        facts = {name: location(self.path, node) for name, node in points.items()}
        if getattr(self.policy, 'include_operation', False):
            facts['operation'] = call_ref(loan.change)['detail']
        name = loan.borrow['detail']
        message = self.policy.message.format(symbol=name, facts=facts)
        self.result.add(self.path, line(use), name, message, facts)

    def function_body(self, block):
        # A label may be reached from either direction, bypassing any earlier statement.
        self.has_jump = any(n['kind'] in ('Goto', 'IndirectGoto', 'Label') for n in expressions(block))
        self.block(block, {}, {})

    def block(self, block, owners, loans):
        # Inner names end at the brace; changes to outer loans survive it.
        owners, loans = owners.copy(), loans.copy()
        for stmt in children(block):
            if stmt['kind'] == 'Compound':
                if self.block(stmt, owners, loans):
                    return True
                continue
            if not self.has_jump and stmt['kind'] in ('Return', 'CXXThrow'):
                self.statement(stmt, owners, loans)
                return True
            self.statement(stmt, owners, loans)
        return False

    def statement(self, stmt, owners, loans):
        rebindable = getattr(self.policy, 'rebindable', False)
        nodes = list(expressions(stmt, rhs_first=rebindable))
        nonlinear = any(n['kind'] in ('If', 'Switch', 'For', 'CXXForRange', 'While', 'Do', 'CXXTry',
                                      'Lambda', 'ConditionalOperator') or
                        (n['kind'] == 'BinaryOperator' and n.get('detail') in ('&&', '||')) for n in nodes)
        changes = {}
        if nonlinear:
            owners = owners.copy()
        for node in nodes:
            if node['kind'] == 'Var':
                if self.policy.owner(node):
                    owners[address(node)] = node
                # An inner vector can borrow an outer element and lend its own elements.
                if (origin := self.policy.borrow(node)) in owners:
                    if self.has_jump or nonlinear:
                        self.gap(node)
                    else:
                        loans[address(node)] = Loan(owners[origin], node)
                        self.result.provenance['borrows'] += 1
            elif (origin := self.policy.change(node)) in owners:
                changes.setdefault(origin, []).append(node)
            elif rebindable and (loan := loans.get(assignment_target(node))):
                # Assignment through a reference writes the referent, not the binding.
                if not any(t.endswith('&') for t in types(loan.borrow)):
                    loan.owner = loan.change = None
                    self.gap(node)
            elif node['kind'] == 'DeclRef' and (loan := loans.get(reference(node))) and loan.change:
                if nonlinear:
                    self.gap(node)
                else:
                    self.report(loan, node)
        # Arguments such as v.push_back(x) are evaluated before the mutation.
        for loan in loans.values():
            if loan.owner is None or loan.change:
                continue
            for change in changes.get(address(loan.owner), ()):
                # Skip only this borrow's initializer, not other calls in the declaration.
                if unwrap(children(loan.borrow)[-1]) is change:
                    continue
                if nonlinear or unwrap(stmt) is not change:
                    self.gap(change)
                else:
                    loan.change = change
                break


def safety_trees(ctx, result):
    if not ctx.cdb:
        for path in sorted(ctx.sources.keys() | ctx.partial) or ['.']:
            result.gap('NO_BUILD_DB', f'{path}: borrow checks require a compilation database')
        return []
    trees = ctx.ast(result, 'NO_AST')
    for path in sorted(ctx.partial - {p for p, _ in trees}):
        result.gap('NO_AST', path)
    return trees


def scan(ctx, result, policy):
    trees = safety_trees(ctx, result)
    if not ctx.cdb:
        return
    result.provenance['borrows'] = 0
    for path, tree in trees:
        scanner = BorrowScan(path, result, policy)
        # Macro-generated functions can lack a declaration range but have a real body.
        for node in walk(tree):
            if function(node) and (block := body(node)):
                scanner.function_body(block)
