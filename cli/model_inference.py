"""Infer unresolved model arguments without importing the project or running its code."""
import ast
from collections import Counter
from copy import deepcopy
from functools import cached_property, lru_cache
from itertools import islice
import tokenize

from .static_values import MAX_TEXT, _writes, static_value


MAX_CHOICES = 16


@lru_cache(maxsize=1)
def _astroid():
    try:
        import astroid
    except ModuleNotFoundError as exc:
        if exc.name != 'astroid':
            raise
        return None
    return astroid


def _sibling_constants(source, module):
    """Allow direct, single-assignment strings in a sibling .py, never follow links."""
    if not module or not module.isidentifier():
        return {}
    path = source.with_name(module + '.py')
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 2_000_000:
            return {}
        with tokenize.open(path) as stream:
            tree = ast.parse(stream.read(), filename=str(path))
    except (OSError, SyntaxError, UnicodeError, RecursionError):
        return {}
    counts = Counter(_writes(tree))
    constants = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target = stmt.targets[0]
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            target = stmt.target
        else:
            continue
        if isinstance(target, ast.Name) and counts[target.id] == 1:
            value = static_value(stmt.value, constants)
            if isinstance(value, str):
                constants[target.id] = value
    return constants


class _LocalImports(ast.NodeTransformer):
    """Keep Astroid's process-wide import cache and sys.path out of project scans."""

    def __init__(self, source):
        self.source = source
        self.constants = {}

    def _constants(self, module):
        if module not in self.constants:
            self.constants[module] = _sibling_constants(self.source, module)
        return self.constants[module]

    def visit_ImportFrom(self, node):
        constants = self._constants(node.module) if node.level <= 1 else {}
        return [self._binding(node, a.asname or a.name, constants.get(a.name))
                for a in node.names]

    def visit_Import(self, node):
        result = []
        for alias in node.names:
            name = alias.asname or alias.name.split('.')[0]
            constants = self._constants(alias.name)
            if constants:
                # A local namespace of literal fields models "import config as cfg".
                body = [self._binding(node, k, v) for k, v in constants.items()]
                namespace = ast.ClassDef(name=name, bases=[], keywords=[], body=body,
                                         decorator_list=[], type_params=[])
                result.append(ast.copy_location(namespace, node))
            else:
                result.append(self._binding(node, name, None))
        return result

    @staticmethod
    def _binding(node, name, text):
        if name == '*':
            raise ValueError('Ambiguous wildcard import')
        target = ast.Name(id=name, ctx=ast.Store())
        value = ast.Constant(text) if text is not None else ast.Name(id='<unknown import>', ctx=ast.Load())
        return ast.copy_location(ast.Assign(targets=[target], value=value), node)


def _position(node):
    return node.lineno, node.col_offset, node.end_lineno, node.end_col_offset


def _shadowed(node, nodes):
    # Astroid can fall back to an outer variable before a local assignment.
    for name in node.nodes_of_class(nodes.Name):
        scope = name.scope()
        if isinstance(scope, nodes.FunctionDef) and name.name in scope.locals:
            if name.lookup(name.name)[0] is not scope:
                return True
    return False


class ModelInference:
    """One lazy Astroid tree per source file. Keep uncertain values separate."""

    def __init__(self, tree, source):
        self.tree, self.source = tree, source

    @cached_property
    def mutated(self):
        # Astroid may return a container's original literal after an in-place change.
        names = set()
        for node in ast.walk(self.tree):
            if isinstance(node, (ast.Subscript, ast.Attribute)) and not isinstance(node.ctx, ast.Load):
                target = node.value
                if isinstance(node, ast.Attribute) and isinstance(target, ast.Name) and target.id == 'self':
                    continue
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                  and node.func.attr in {'update', 'append', 'extend', 'insert', 'pop', 'remove',
                                         'clear', 'sort', 'reverse', 'setdefault'}):
                target = node.func.value
            else:
                continue
            names.update(n.id for n in ast.walk(target) if isinstance(n, ast.Name))
        return names

    @cached_property
    def expressions(self):
        from astroid.builder import AstroidBuilder
        from astroid.rebuilder import TreeRebuilder

        astroid = _astroid()
        # TreeRebuilder removes docstrings. Work on a copy, preserving the original
        # source coordinates, including distinct nested expressions on one line.
        local = _LocalImports(self.source).visit(deepcopy(self.tree))
        ast.fix_missing_locations(local)
        builder = AstroidBuilder(astroid.MANAGER, apply_transforms=False)
        tree = TreeRebuilder(astroid.MANAGER).visit_module(local, '', str(self.source), False)
        nodes = astroid.nodes
        for attr in tree.nodes_of_class(nodes.AssignAttr):
            if isinstance(attr.expr, nodes.Name) and attr.expr.name == 'self':
                builder.delayed_assattr(attr)
        types = (nodes.Name, nodes.Attribute, nodes.Subscript, nodes.Call)
        return {_position(n): n for n in tree.nodes_of_class(types)}

    def strings(self, expression):
        """Return string choices and whether they identify a single unambiguous value."""
        if not (isinstance(expression, (ast.Name, ast.Attribute, ast.Subscript))
                or isinstance(expression, ast.Call) and isinstance(expression.func, ast.Name)):
            return [], False
        astroid = _astroid()
        if astroid is None:
            return [], False
        nodes = astroid.nodes
        try:
            node = self.expressions.get(_position(expression))
            if node is None or _shadowed(node, nodes):
                return [], False
            choices = set()
            complete = not any(n.id in self.mutated for n in ast.walk(expression)
                               if isinstance(n, ast.Name))
            conditional = (nodes.If, nodes.IfExp, nodes.For, nodes.While, nodes.Try, nodes.Match)
            for index, inferred in enumerate(islice(node.infer(), MAX_CHOICES + 1)):
                if index == MAX_CHOICES:
                    complete = False
                    break
                if (isinstance(inferred, nodes.Const)
                        and isinstance(inferred.value, str) and 0 < len(inferred.value) <= MAX_TEXT):
                    choices.add(inferred.value)
                    if not inferred.lineno or any(
                            isinstance(parent, conditional) and not parent.parent_of(node)
                            for parent in inferred.node_ancestors()):
                        complete = False
                else:
                    # Function defaults may be overridden (Const + Uninferable).
                    complete = False
            return sorted(choices), complete and len(choices) == 1
        except (astroid.exceptions.AstroidError, ValueError, RecursionError, TypeError,
                AttributeError, IndexError, KeyError):
            return [], False
