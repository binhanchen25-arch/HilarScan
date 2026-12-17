"""Bounded, file-local propagation for Python call arguments. Never execute project code."""
import ast
from collections import Counter
from dataclasses import dataclass
import re
from string import Formatter


UNKNOWN = object()
# Keep repeated doubling, format widths and nested expressions bounded.
MAX_TEXT = 1024
MAX_DEPTH = 32


@dataclass(frozen=True)
class Imported:
    path: str


def _join(parts, separator=''):
    result = []
    size = 0
    for part in parts:
        if not isinstance(part, str):
            return UNKNOWN
        size += len(part) + (len(separator) if result else 0)
        if size > MAX_TEXT:
            return UNKNOWN
        result.append(part)
    return separator.join(result)


def _format(template, args, keywords):
    """Only simple fields. No attribute access, indexing or arbitrary format specs."""
    auto = 0
    manual = False
    for text, field, spec, conversion in Formatter().parse(template):
        yield text
        if field is None:
            continue
        if spec or conversion not in (None, 's'):
            yield UNKNOWN
            return
        if not field and not manual:
            value = args[auto]
            auto += 1
        elif field.isdecimal() and not auto:
            value = args[int(field)]
            manual = True
        elif field.isidentifier():
            value = keywords[field]
        else:
            yield UNKNOWN
            return
        yield str(value) if type(value) in (str, int) else UNKNOWN


def _percent(template, node, resolve):
    nodes = node.elts if isinstance(node, ast.Tuple) else [node]
    values = tuple(resolve(item) for item in nodes)
    if any(type(v) not in (str, int) for v in values):
        return UNKNOWN
    if not re.fullmatch(r'(?:[^%]|%[%sd])*', template):
        return UNKNOWN
    if len(template) + sum(len(str(v)) for v in values) > MAX_TEXT:
        return UNKNOWN
    return template % values


def static_value(node, env, depth=0):
    """Resolve small immutable values. Distinguish an explicit None from missing evidence."""
    if depth > MAX_DEPTH:
        return UNKNOWN

    def resolve(child):
        return static_value(child, env, depth + 1)

    if isinstance(node, ast.Constant):
        value = node.value
        if (value is None or isinstance(value, str) and len(value) <= MAX_TEXT
                or type(value) is int and value.bit_length() <= 64):
            return value
    elif isinstance(node, ast.Name):
        return env.get(node.id, UNKNOWN)
    elif isinstance(node, ast.Attribute):
        base = resolve(node.value)
        if isinstance(base, Imported) and len(base.path) + len(node.attr) < MAX_TEXT:
            return Imported(base.path + '.' + node.attr)
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _join((resolve(node.left), resolve(node.right)))
    elif isinstance(node, ast.JoinedStr):
        return _join(resolve(part) for part in node.values)
    elif isinstance(node, ast.FormattedValue):
        value = resolve(node.value)
        if (type(value) in (str, int) and node.conversion in (-1, ord('s'))
                and node.format_spec is None):
            return str(value)
    elif isinstance(node, ast.IfExp):
        left, right = resolve(node.body), resolve(node.orelse)
        return left if left == right else UNKNOWN
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        template = resolve(node.left)
        if isinstance(template, str):
            try:
                return _percent(template, node.right, resolve)
            except (TypeError, ValueError):
                return UNKNOWN
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        method = node.func.attr
        if method not in ('format', 'join', 'strip', 'lower', 'upper'):
            return UNKNOWN
        text = resolve(node.func.value)
        if not isinstance(text, str):
            return UNKNOWN
        if method == 'join' and len(node.args) == 1 and not node.keywords:
            items = node.args[0]
            if isinstance(items, (ast.List, ast.Tuple)):
                return _join((resolve(v) for v in items.elts), text)
        if method == 'format' and not any(isinstance(a, ast.Starred) for a in node.args):
            args = [resolve(a) for a in node.args]
            keywords = {kw.arg: resolve(kw.value) for kw in node.keywords}
            if None not in keywords and len(keywords) == len(node.keywords):
                try:
                    return _join(_format(text, args, keywords))
                except (IndexError, KeyError, ValueError):
                    return UNKNOWN
        if not node.args and not node.keywords and method in ('strip', 'lower', 'upper'):
            return _join([getattr(text, method)()])
    return UNKNOWN


def _imports(node):
    for alias in node.names:
        if isinstance(node, ast.Import):
            head = alias.name.split('.')[0]
            yield alias.asname or head, alias.name if alias.asname else head
        else:
            path = f'{node.module}.{alias.name}' if node.module and not node.level else ''
            yield alias.asname or alias.name, path


def _writes(node):
    """Names bound in this scope, including names not represented by ast.Name."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        yield node.name
        return
    if isinstance(node, ast.Lambda):
        return
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        for name, _ in _imports(node):
            yield name
    elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
        yield node.id
    elif isinstance(node, ast.arg):
        yield node.arg
    elif isinstance(node, ast.ExceptHandler) or type(node).__name__ in (
            'MatchAs', 'MatchStar', 'MatchMapping', 'TypeVar', 'ParamSpec', 'TypeVarTuple'):
        yield getattr(node, 'name', None) or getattr(node, 'rest', None)
    elif isinstance(node, ast.comprehension):
        # Iteration variables live in the comprehension, not the enclosing function.
        for item in [node.iter, *node.ifs]:
            yield from _writes(item)
        return
    for child in ast.iter_child_nodes(node):
        yield from _writes(child)


class StaticCalls(ast.NodeVisitor):
    """Pass each call to a consumer with the bindings known at that point."""

    def __init__(self, tree, external, consume):
        self.external = external
        self.consume = consume
        self.env = {}
        self.class_parent = None
        self.escaped = {name for n in ast.walk(tree) if isinstance(n, (ast.Global, ast.Nonlocal))
                        for name in n.names}
        self.rebound = self._rebound(Counter(_writes(tree)))

    def _rebound(self, counts):
        return {name for name, count in counts.items() if count > 1} | self.escaped

    def _block(self, body, env):
        previous, self.env = self.env, env
        for stmt in body:
            self.visit(stmt)
        result, self.env = self.env, previous
        return result

    def _forget(self, names):
        for name in names:
            if name == '*':
                self.env.clear()
            else:
                self.env.pop(name, None)

    def visit_Import(self, node):
        for name, path in _imports(node):
            self._forget([name])
            if name != '*' and name not in self.escaped and path.split('.')[0] in self.external:
                self.env[name] = Imported(path)

    visit_ImportFrom = visit_Import

    def visit_Name(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self._forget([node.id])

    def _assign(self, targets, expression):
        self.visit(expression)
        # Evaluate every RHS before changing any binding, including a, b = b, a.
        values = []
        for target in targets:
            if (isinstance(target, (ast.Tuple, ast.List))
                    and isinstance(expression, (ast.Tuple, ast.List))
                    and len(target.elts) == len(expression.elts)
                    and not any(isinstance(x, ast.Starred) for x in target.elts + expression.elts)):
                values.extend(zip(target.elts, expression.elts))
            else:
                values.append((target, expression))
        bindings = [(target, static_value(value, self.env)) for target, value in values]
        for target, value in bindings:
            self.visit(target)
            if isinstance(target, ast.Name) and target.id not in self.escaped and value is not UNKNOWN:
                self.env[target.id] = value

    def visit_Assign(self, node):
        self._assign(node.targets, node.value)

    def visit_AnnAssign(self, node):
        self.visit(node.annotation)
        if node.value is not None:
            self._assign([node.target], node.value)

    def visit_AugAssign(self, node):
        self.visit(node.value)
        if isinstance(node.target, ast.Name) and isinstance(node.op, ast.Add):
            name = node.target.id
            self.env[name] = _join((self.env.get(name), static_value(node.value, self.env)))
        else:
            self.visit(node.target)

    def visit_If(self, node):
        self.visit(node.test)
        left = self._block(node.body, self.env.copy())
        right = self._block(node.orelse, self.env.copy())
        self.env = {name: v for name, v in left.items() if right.get(name, UNKNOWN) == v}

    def _uncertain(self, node):
        # A loop can run zero or many times. Exceptions and pattern matches can
        # skip assignments. Do not carry writes between possible execution paths.
        self._forget(_writes(node))
        for _, field in ast.iter_fields(node):
            if isinstance(field, ast.AST):
                self.visit(field)
            elif isinstance(field, list) and field:
                if isinstance(field[0], ast.stmt):
                    self._block(field, self.env.copy())
                else:
                    for part in field:
                        self._block([part], self.env.copy())

    visit_For = visit_AsyncFor = visit_While = _uncertain
    visit_Try = visit_TryStar = visit_Match = _uncertain
    visit_With = visit_AsyncWith = _uncertain

    def visit_FunctionDef(self, node):
        for decorator in getattr(node, 'decorator_list', []):
            self.visit(decorator)
        self.visit(node.args)
        if not isinstance(node, ast.Lambda):
            self._forget([node.name])
        body = [node.body] if isinstance(node, ast.Lambda) else node.body
        counts = Counter(name for part in [node.args, *body] for name in _writes(part))
        # A closure observes later rebindings. Only capture stable, unshadowed names.
        parent = self.env if self.class_parent is None else self.class_parent
        env = {k: v for k, v in parent.items() if k not in counts and k not in self.rebound}
        saved = self.rebound, self.class_parent
        self.rebound, self.class_parent = self._rebound(counts), None
        self._block(body, env)
        self.rebound, self.class_parent = saved

    visit_AsyncFunctionDef = visit_Lambda = visit_FunctionDef

    def visit_ClassDef(self, node):
        for part in [*node.decorator_list, *node.bases, *node.keywords]:
            self.visit(part)
        previous = self.class_parent
        if previous is None:
            self.class_parent = self.env
        self._block(node.body, self.class_parent.copy())
        self.class_parent = previous
        self._forget([node.name])

    def _comprehension(self, node):
        self._forget(_writes(node))  # Assignment expressions escape the comprehension.
        env = self.env.copy()
        for gen in node.generators:
            for name in _writes(gen.target):
                env.pop(name, None)
        self._block(ast.iter_child_nodes(node), env)

    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = _comprehension

    def visit_Call(self, node):
        self.generic_visit(node)
        func = static_value(node.func, self.env)
        if isinstance(func, Imported):
            self.consume(node, func.path, self.env)
