"""Python lexical scopes for bare-name call binding (#70, #71).

One pass over a tree-sitter Python tree builds every scope Python creates --
module, function, lambda, class, comprehension -- and records each name each
scope binds. `resolve` then answers what a bare name denotes at a call site the
way CPython does: the innermost scope that binds it, enclosing CLASS scopes
skipped from inside a function or comprehension, `global` and `nonlocal`
honoured.

Node ids are not computed here. A definition is reported by `qualname` and by
whether it sits at module scope; `extract/ast.py` turns that into an id. The
collector records the scope each call node is EVALUATED in, so the extractor
and the collector cannot disagree about where a call sits.

Spec: docs/superpowers/specs/2026-10-04-python-scope-identity-design.md, §4.2.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

#: (local name, kind, target) for each name one import statement binds. kind is
#: "symbol", "alias", "external", "unresolved" or "unknown"; see
#: `ast._python_import_bindings`.
ImportBindings = Callable[[Any], list[tuple[str, str, str | None]]]
#: A def/class node's name segment exactly as its graph node records it, or None.
NameOf = Callable[[Any], str | None]

_COMPREHENSIONS = frozenset({
    "list_comprehension", "set_comprehension", "dictionary_comprehension", "generator_expression",
})
#: Node types whose identifiers are all binding targets (`a, (b, *c) = ...`).
_TARGET_CONTAINERS = frozenset({
    "pattern_list", "tuple_pattern", "list_pattern", "tuple", "list",
    "expression_list", "parenthesized_expression", "list_splat_pattern", "as_pattern_target",
})
_SPLATS = frozenset({"list_splat_pattern", "dictionary_splat_pattern", "splat_pattern"})
#: Methods that are handed the class as their first argument without a
#: decorator saying so.
_CLASS_FIRST_METHODS = frozenset({"__new__", "__init_subclass__", "__class_getitem__"})
#: Expressions whose value is an instance of a builtin type whatever they hold.
#: `none` is absent on purpose: `None` has no method to call, so it says nothing.
_BUILTIN_LITERALS = frozenset({
    "string", "concatenated_string", "integer", "float", "true", "false",
    "list", "dictionary", "set", "tuple", *_COMPREHENSIONS,
})
#: Builtins whose RESULT is always an instance of exactly a builtin type, so a
#: method called on it is never one the repository defines.
#:
#: Absent on purpose, because what they return is decided by the argument:
#: `str`, `repr`, `format`, `bytes` and `ascii` hand back whatever `__str__`,
#: `__repr__`, `__format__` or `__bytes__` returned, which may be an instance
#: of a SUBCLASS the repository defines; `reversed` and `divmod` return what
#: `__reversed__` and `__divmod__` return; and `super`, `getattr`, `next`,
#: `iter`, `min`, `max`, `sum`, `type`, `vars`, `abs`, `round` and `complex`
#: can each hand back an object of the repository.
_BUILTIN_TYPED_RESULTS = frozenset({
    "all", "any", "bin", "bool", "bytearray", "callable", "chr", "dict", "dir",
    "enumerate", "filter", "float", "frozenset", "hasattr", "hash", "hex", "id",
    "input", "int", "isinstance", "issubclass", "len", "list", "map", "memoryview",
    "object", "oct", "open", "ord", "print", "range", "set", "slice", "sorted",
    "tuple", "zip",
})


@dataclass(frozen=True)
class Binder:
    """One thing that binds a name in a scope."""

    kind: str  # "def" | "class" | "import" | "value"
    qualname: str | None = None
    module_level: bool = False
    import_kind: str | None = None
    target: str | None = None
    none_literal: bool = False  # a value binder whose value is the literal `None`
    #: For a value binder, what ONE statement says the value is (see
    #: `_value_origin`) and the scope that statement is evaluated in. None where
    #: the statement does not say: a parameter, a loop target, an unpacking.
    origin: tuple[str, str, PyScope] | None = None
    #: For the first parameter of a method: the class scope the method is
    #: written in, so the name is an instance of that class (#73).
    instance_of: PyScope | None = None
    #: For the first parameter of a class method: the class scope it is written
    #: in, so the name is that class or one derived from it (#73).
    class_of: PyScope | None = None


_VALUE = Binder("value")
_NONE_VALUE = Binder("value", none_literal=True)


@dataclass(eq=False)
class PyScope:
    kind: str  # "module" | "function" | "lambda" | "class" | "comprehension"
    parent: PyScope | None
    qualname: str
    binders: dict[str, list[Binder]] = field(default_factory=dict)
    globals: set[str] = field(default_factory=set)
    nonlocals: set[str] = field(default_factory=set)
    #: On the module scope: the file has a `from m import *`, so a name it binds
    #: nowhere else may still be bound.
    star_import: bool = False

    def bind(self, name: str, binder: Binder) -> None:
        self.binders.setdefault(name, []).append(binder)

    @property
    def prefix(self) -> str:
        return f"{self.qualname}." if self.qualname else ""


@dataclass(frozen=True)
class Resolution:
    """What a bare name denotes at one call site."""

    #: "member" is `qualname`, an attribute of the in-repo module file `target` (#90).
    kind: str  # "def" | "symbol" | "alias" | "member" | "external" | "ambiguous-import" | "value" | "none"
    qualname: str | None = None
    module_level: bool = False
    target: str | None = None


@dataclass(frozen=True)
class Receiver:
    """What the object a method is called on IS, where the source states it.

    `definition` is None for an instance of a builtin type. Otherwise it is
    what a bare name denotes in this file: the class the object was built from,
    or the class itself. It may denote a function instead; whoever reads it
    finds no method under a function and binds by name as before.
    """

    definition: Resolution | None = None
    #: "self" or "super" where `definition` is the class the CALL is written in
    #: and the method is to be looked for along that class's bases (#73). None
    #: where `definition` is the receiver's own class and nothing is walked.
    walk: str | None = None


_BUILTIN_RECEIVER = Receiver()


@dataclass
class ScopeTable:
    module: PyScope
    call_scope: dict[int, PyScope]
    definitions: dict[int, tuple[str, bool]]
    #: class definition node id -> the scope of its body
    class_scope: dict[int, PyScope] = field(default_factory=dict)
    #: id() of a class scope -> the names its methods assign on the instance
    #: (`self.name = ...`). An instance attribute shadows a method of the name.
    instance_binds: dict[int, set[str]] = field(default_factory=dict)
    #: id() of a class scope -> the names set on the CLASS outside its body:
    #: `K.name = ...` anywhere in the file, and `cls.name = ...` in one of its
    #: class methods, which sets it on the class or on one derived from it.
    class_binds: dict[int, set[str]] = field(default_factory=dict)
    #: id() of a class scope -> the names a `def` or `class` binds under an
    #: `if`, a `try`, a loop or a `with` of the class body: there only if that
    #: statement ran it. And the names a `type` statement of the body binds,
    #: which are recorded nowhere else: no other reader asks for them.
    conditional: dict[int, set[str]] = field(default_factory=dict)
    #: identifier node id -> the scope the name is EVALUATED in. A default and
    #: a decorator are evaluated where the `def` is written, not inside it.
    name_scope: dict[int, PyScope] = field(default_factory=dict)

    def scope_of_call(self, call_node: Any) -> PyScope:
        return self.call_scope.get(call_node.id, self.module)

    def scope_of_name(self, identifier_node: Any) -> PyScope | None:
        """Where a name is evaluated, or None for one the collector did not walk."""
        return self.name_scope.get(identifier_node.id)

    def module_defines(self, name: str) -> bool:
        """A def or class at module scope binds `name`, so `_make_id(file, name)` is its id."""
        return any(
            b.kind in ("def", "class") and b.module_level for b in self.module.binders.get(name, ())
        )


def _text(node: Any) -> str:
    return node.text.decode("utf-8", errors="ignore") if node is not None and node.text else ""


def _target_names(node: Any) -> Iterator[str]:
    """Every identifier a binding target binds: `a`, `a, (b, *c)`, `[a, b]`."""
    if node is None:
        return
    if node.type == "identifier":
        yield _text(node)
    elif node.type in _TARGET_CONTAINERS:
        for child in node.named_children:
            yield from _target_names(child)


def _unparenthesized(node: Any) -> Any:
    """The expression inside any parentheses around it, or None when there is none."""
    while node is not None and node.type == "parenthesized_expression":
        node = next((child for child in node.named_children if child.type != "comment"), None)
    return node


def _value_origin(node: Any) -> tuple[str, str] | None:
    """What an expression's own text says its value is, or None.

    ("literal", "") for a literal of a builtin type; ("call", text) for the
    result of a call, `text` being what is called as written. Nothing else is
    read: an attribute, a subscript or a conditional says too little.

    Only a bare NAME is ever resolved from that text. `a.b()` and `f()()` give
    a text that no scope binds and no builtin is named, so they stay unstated
    without a test of the node's type here.
    """
    node = _unparenthesized(node)
    if node is None:
        return None
    if node.type in _BUILTIN_LITERALS:
        return ("literal", "")
    if node.type == "call":
        return ("call", _text(node.child_by_field_name("function")))
    return None


def _alias_origin(node: Any) -> tuple[str, str] | None:
    """("name", text) for a bare name, ("attr", "obj.attr") for one attribute of a name.

    What an assignment of such an expression binds is the thing the expression
    names, so a call of the new name is a call of that thing (#90). Anything
    longer (`a.b.c`, `f().x`, a subscript) says too little and gives None.
    """
    node = _unparenthesized(node)
    if node is None:
        return None
    if node.type == "identifier":
        return ("name", _text(node))
    if node.type == "attribute":
        obj, attr = node.child_by_field_name("object"), node.child_by_field_name("attribute")
        if obj is not None and obj.type == "identifier" and attr is not None:
            return ("attr", f"{_text(obj)}.{_text(attr)}")
    return None


def _value_binder(value: Any, scope: PyScope, handed_over: bool = False) -> Binder:
    """The binder of a name one statement binds to `value`, evaluated in `scope`.

    `handed_over` is a `with ... as name`: the name gets what the value's
    `__enter__` returns, which for a class of the repository is not stated.
    """
    origin = _value_origin(value)
    if origin is None:
        alias = None if handed_over else _alias_origin(value)
        return _VALUE if alias is None else Binder("value", origin=(alias[0], alias[1], scope))
    how, name = origin
    return Binder("value", origin=("with" if handed_over and how == "call" else how, name, scope))


def _parameter_names(params: Any) -> Iterator[str]:
    for child in params.named_children:
        if child.type == "identifier":
            yield _text(child)
        elif child.type in ("default_parameter", "typed_default_parameter"):
            yield from _target_names(child.child_by_field_name("name"))
        elif child.type == "typed_parameter":
            for part in child.named_children:
                if part.type == "identifier":
                    yield _text(part)
                    break
                if part.type in _SPLATS:
                    yield from (_text(c) for c in part.named_children if c.type == "identifier")
                    break
        elif child.type in _SPLATS:
            yield from (_text(c) for c in child.named_children if c.type == "identifier")


def _instance_parameter(params: Any) -> str | None:
    """The name of a method's first parameter, where it is a plain one.

    `def m(self, ...)` and `def m(self: Self, ...)`. A method that starts with
    `*args`, or with a parameter that has a default, has no parameter that is
    sure to be the instance.
    """
    first = next((child for child in params.named_children if child.type != "comment"), None)
    if first is not None and first.type == "typed_parameter":
        first = next(iter(first.named_children), None)
    return _text(first) if first is not None and first.type == "identifier" else None


def _first_parameter_is(node: Any, name: str) -> str | None:
    """What the first parameter of a `def` in a class body is handed:
    "instance", "class", or None for a static method."""
    parent = node.parent
    decorators: set[str] = set()
    if parent is not None and parent.type == "decorated_definition":
        decorators = {_text(child).lstrip("@").strip() for child in parent.children if child.type == "decorator"}
    if name in _CLASS_FIRST_METHODS or "classmethod" in decorators:
        return "class"
    return None if "staticmethod" in decorators else "instance"


def _straight_in_class_body(node: Any) -> bool:
    """A `def` or `class` that is one of a class body's own statements, and
    not one under an `if`, a `try`, a loop or a `with` of that body."""
    statement = node
    if node.parent is not None and node.parent.type == "decorated_definition":
        statement = node.parent
    block = statement.parent
    return block is not None and block.parent is not None and block.parent.type == "class_definition"


def _attribute_targets(node: Any) -> Iterator[tuple[str, str]]:
    """(name, attribute) for every `name.attribute` a binding target assigns."""
    if node is None:
        return
    if node.type == "attribute":
        obj = node.child_by_field_name("object")
        # `*self.name, rest = ...` parses as the attribute `name` of a splat of `self`.
        if obj is not None and obj.type == "list_splat" and obj.named_child_count == 1:
            obj = obj.named_children[0]
        if obj is not None and obj.type == "identifier":
            yield _text(obj), _text(node.child_by_field_name("attribute"))
    elif node.type in _TARGET_CONTAINERS:
        for child in node.named_children:
            yield from _attribute_targets(child)


def _parameter_expressions(params: Any) -> Iterator[Any]:
    """Defaults and annotations: evaluated where the def or lambda itself is."""
    for child in params.named_children:
        for name in ("value", "type"):
            part = child.child_by_field_name(name)
            if part is not None:
                yield part


def _pattern_captures(node: Any) -> Iterator[str]:
    """Names a `case` pattern captures. `_` captures nothing; a dotted name is a value."""
    kind = node.type
    if kind == "dotted_name":
        parts = node.named_children
        if len(parts) == 1 and parts[0].type == "identifier" and _text(parts[0]) != "_":
            yield _text(parts[0])
        return
    if kind in _SPLATS:
        for child in node.named_children:
            if child.type == "identifier" and _text(child) != "_":
                yield _text(child)
        return
    if kind == "as_pattern":
        # In a case pattern the alias is a bare identifier child with no field name.
        for child in node.named_children:
            if child.type == "identifier":
                if _text(child) != "_":
                    yield _text(child)
            elif child.type == "as_pattern_target":
                yield from _target_names(child)
            else:
                yield from _pattern_captures(child)
        return
    if kind in ("keyword_pattern", "class_pattern"):
        # `P(x=fn)`: the keyword and the class are not captures.
        for child in node.named_children[1:]:
            yield from _pattern_captures(child)
        return
    if kind == "dict_pattern":
        for index, child in enumerate(node.children):
            if node.field_name_for_child(index) != "key" and child.is_named:
                yield from _pattern_captures(child)
        return
    for child in node.named_children:
        yield from _pattern_captures(child)


def collect_scopes(root: Any, import_bindings: ImportBindings, name_of: NameOf) -> ScopeTable:
    """Every scope in one Python file, what each binds, and where each call is evaluated."""
    module = PyScope("module", None, "")
    call_scope: dict[int, PyScope] = {}
    definitions: dict[int, tuple[str, bool]] = {}
    scopes: list[PyScope] = [module]
    class_scope: dict[int, PyScope] = {}
    #: id() of the binder a class statement makes -> the scope of that class's body
    class_body: dict[int, PyScope] = {}
    conditional: dict[int, set[str]] = {}
    name_scope: dict[int, PyScope] = {}
    #: (scope the statement is in, name, attribute) for each `name.attribute`
    #: that a statement assigns or deletes
    attribute_binds: list[tuple[PyScope, str, str]] = []

    def open_scope(kind: str, parent: PyScope, qualname: str) -> PyScope:
        inner = PyScope(kind, parent, qualname)
        scopes.append(inner)
        return inner

    def bind_parameters(params: Any, inner: PyScope, outer: PyScope, first: Binder | None = None) -> None:
        """`first` is what a method's first parameter is, where the def says."""
        handed = _instance_parameter(params) if first is not None else None
        for name in _parameter_names(params):
            inner.bind(name, first if first is not None and name == handed else _VALUE)
        for expression in _parameter_expressions(params):
            visit(expression, outer)

    def visit_definition(node: Any, scope: PyScope) -> None:
        raw = _text(node.child_by_field_name("name"))
        segment = name_of(node)
        if not raw or segment is None:
            for child in node.children:
                visit(child, scope)
            return
        is_function = node.type == "function_definition"
        qualname = f"{scope.prefix}{segment}"
        module_level = scope.kind == "module"
        definitions[node.id] = (qualname, module_level)
        binder = Binder("def" if is_function else "class", qualname=qualname, module_level=module_level)
        scope.bind(raw, binder)
        if scope.kind == "class" and not _straight_in_class_body(node):
            conditional.setdefault(id(scope), set()).add(raw)
        inner = open_scope("function" if is_function else "class", scope, qualname)
        if not is_function:
            class_scope[node.id] = inner
            class_body[id(binder)] = inner
        # A method: a def written directly in a class body. Its first parameter
        # is the instance, or the class for a class method and the few methods
        # that are handed it without a decorator; a static method has neither.
        first: Binder | None = None
        if is_function and scope.kind == "class":
            handed = _first_parameter_is(node, raw)
            if handed == "instance":
                first = Binder("value", instance_of=scope)
            elif handed == "class":
                first = Binder("value", class_of=scope)
        for index, child in enumerate(node.children):
            field_name = node.field_name_for_child(index)
            if field_name == "body":
                visit(child, inner)
            elif field_name == "parameters":
                bind_parameters(child, inner, scope, first)
            elif field_name != "name":
                # bases, the return annotation, type parameters: evaluated in the
                # enclosing scope (decorators sit outside this node already)
                visit(child, scope)

    def visit_lambda(node: Any, scope: PyScope) -> None:
        inner = open_scope("lambda", scope, scope.qualname)
        for index, child in enumerate(node.children):
            field_name = node.field_name_for_child(index)
            if field_name == "parameters":
                bind_parameters(child, inner, scope)
            elif field_name == "body":
                visit(child, inner)

    def visit_comprehension(node: Any, scope: PyScope) -> None:
        inner = open_scope("comprehension", scope, scope.qualname)
        first = True
        for child in node.children:
            if child.type != "for_in_clause":
                visit(child, inner)
                continue
            for name in _target_names(child.child_by_field_name("left")):
                inner.bind(name, _VALUE)
            for index, part in enumerate(child.children):
                field_name = child.field_name_for_child(index)
                if field_name == "left":
                    continue
                # The FIRST iterable is evaluated in the enclosing scope, so a
                # class-body comprehension can iterate a class-level name.
                visit(part, scope if first and field_name == "right" else inner)
            first = False

    def visit(node: Any, scope: PyScope) -> None:
        kind = node.type
        if kind in ("function_definition", "class_definition"):
            visit_definition(node, scope)
            return
        if kind == "lambda":
            visit_lambda(node, scope)
            return
        if kind in _COMPREHENSIONS:
            visit_comprehension(node, scope)
            return
        if kind == "global_statement":
            scope.globals.update(_text(c) for c in node.named_children if c.type == "identifier")
            return
        if kind == "nonlocal_statement":
            scope.nonlocals.update(_text(c) for c in node.named_children if c.type == "identifier")
            return
        if kind in ("import_statement", "import_from_statement"):
            if any(child.type == "wildcard_import" for child in node.children):
                module.star_import = True
            for local, import_kind, target in import_bindings(node):
                scope.bind(local, Binder("import", import_kind=import_kind, target=target))
            return
        if kind == "identifier":
            name_scope[node.id] = scope
            return
        if kind == "call":
            call_scope[node.id] = scope
        elif kind == "assignment":
            # An annotation with no value (`x: int`) binds only in a function.
            right = node.child_by_field_name("right")
            if right is not None or scope.kind in ("function", "lambda"):
                left = node.child_by_field_name("left")
                if right is not None and right.type == "none":
                    binder = _NONE_VALUE
                elif left is not None and left.type == "identifier":
                    binder = _value_binder(right, scope)
                else:
                    binder = _VALUE  # an unpacking: which part each name gets is not read
                for name in _target_names(left):
                    scope.bind(name, binder)
                if right is not None:
                    attribute_binds.extend((scope, name, attr) for name, attr in _attribute_targets(left))
        elif kind == "augmented_assignment":
            for name in _target_names(node.child_by_field_name("left")):
                scope.bind(name, _VALUE)
            attribute_binds.extend(
                (scope, name, attr) for name, attr in _attribute_targets(node.child_by_field_name("left"))
            )
        elif kind == "named_expression":
            # PEP 572: a walrus binds in the nearest scope that is not a comprehension.
            home = scope
            while home.kind == "comprehension" and home.parent is not None:
                home = home.parent
            for name in _target_names(node.child_by_field_name("name")):
                home.bind(name, _VALUE)
        elif kind == "for_statement":
            for name in _target_names(node.child_by_field_name("left")):
                scope.bind(name, _VALUE)
            attribute_binds.extend(
                (scope, name, attr) for name, attr in _attribute_targets(node.child_by_field_name("left"))
            )
        elif kind == "as_pattern" and node.parent is not None and node.parent.type != "case_pattern":
            # `with ... as x` and `except E as x`. A case pattern's `as` is a capture.
            alias = node.child_by_field_name("alias")
            binder = _VALUE
            if (
                node.parent.type == "with_item"
                and alias is not None
                and [child.type for child in alias.named_children] == ["identifier"]
            ):
                binder = _value_binder(node.named_children[0], scope, handed_over=True)
            for name in _target_names(alias):
                scope.bind(name, binder)
            attribute_binds.extend((scope, name, attr) for name, attr in _attribute_targets(alias))
        elif kind == "delete_statement":
            for child in node.named_children:
                for name in _target_names(child):
                    scope.bind(name, _VALUE)
                # `del K.name`: the class has the name no longer, whatever its body says.
                attribute_binds.extend((scope, name, attr) for name, attr in _attribute_targets(child))
        elif kind == "case_clause":
            for child in node.named_children:
                if child.type == "case_pattern":
                    for name in _pattern_captures(child):
                        scope.bind(name, _VALUE)
        elif kind == "type_alias_statement" and scope.kind == "class":
            # `type step = int` in a class body binds `step` there, over a
            # `def step` written before it. Kept for the class alone (#73).
            alias = node.child_by_field_name("left")
            while alias is not None and alias.type != "identifier":
                alias = next(iter(alias.named_children), None)
            if alias is not None:
                conditional.setdefault(id(scope), set()).add(_text(alias))
        for child in node.children:
            visit(child, scope)

    visit(root, module)
    _relocate_declarations(scopes, module)
    # `self.name = ...`: an attribute set on a name that is a method's instance
    # parameter is an instance attribute of that method's class. Read after the
    # declarations have moved, so the name is looked up where it is bound.
    # `cls.name = ...` in a class method, and `K.name = ...` where `K` is a
    # class statement of this file, set the name on a CLASS: on `K`, or on the
    # class the method is written in or one derived from it.
    instance_binds: dict[int, set[str]] = {}
    class_binds: dict[int, set[str]] = {}
    for scope, name, attr in attribute_binds:
        home = resolving_scope(scope, name)
        for binder in home.binders[name] if home is not None else ():
            if binder.instance_of is not None:
                instance_binds.setdefault(id(binder.instance_of), set()).add(attr)
            on_class = binder.class_of if binder.class_of is not None else class_body.get(id(binder))
            if on_class is not None:
                class_binds.setdefault(id(on_class), set()).add(attr)
    return ScopeTable(
        module, call_scope, definitions, class_scope, instance_binds, class_binds, conditional, name_scope
    )


def _relocate_declarations(scopes: list[PyScope], module: PyScope) -> None:
    """Move the binders of `global` and `nonlocal` names to the scope they bind in.

    Innermost first, so a chain of `nonlocal` declarations ends at its owner.
    `nonlocal` needs nothing else: once its binders sit in the owning function,
    the ordinary lookup walk reaches that function first.
    """
    for scope in reversed(scopes):
        for name in scope.globals:
            moved = scope.binders.pop(name, [])
            if moved:
                module.binders.setdefault(name, []).extend(moved)
        for name in scope.nonlocals:
            moved = scope.binders.pop(name, [])
            home = _nonlocal_home(scope, name)
            if moved and home is not None:
                home.binders.setdefault(name, []).extend(moved)


def _nonlocal_home(scope: PyScope, name: str) -> PyScope | None:
    current = scope.parent
    while current is not None and current.kind != "module":
        if current.kind in ("function", "lambda") and (name in current.binders or name in current.nonlocals):
            return current
        current = current.parent
    return None


def _module_of(scope: PyScope) -> PyScope:
    while scope.parent is not None:
        scope = scope.parent
    return scope


def resolving_scope(scope: PyScope, name: str) -> PyScope | None:
    """The scope whose binding of `name` a lookup from `scope` reaches, or None."""
    if name in scope.globals:
        module = _module_of(scope)
        return module if name in module.binders else None
    current: PyScope | None = scope
    starting = True
    while current is not None:
        # A class scope is visible only to statements directly in its body.
        if (starting or current.kind != "class") and name in current.binders:
            return current
        starting = False
        current = current.parent
    return None


def resolve(scope: PyScope, name: str, _following: frozenset[int] = frozenset()) -> Resolution:
    """What a bare `name` denotes when called from `scope`."""
    home = resolving_scope(scope, name)
    return Resolution("none") if home is None else _outcome(home.binders[name], _following)


def _aliased(binder: Binder, origin: tuple[str, str, PyScope], following: frozenset[int]) -> Resolution:
    """What the one assignment `name = <name or module.attr>` makes the name denote (#90).

    A definition or an imported symbol stays what it is. `module.attr` is
    "member": the attribute of an in-repo module, bound as the call
    `module.attr()` is. Anything else, and a name that leads back to itself, is
    a value as before.
    """
    how, text, scope = origin
    if id(binder) in following:
        return Resolution("value")
    following = following | {id(binder)}
    if how == "name":
        found = resolve(scope, text, following)
        return found if found.kind in ("def", "symbol", "member") else Resolution("value")
    module_name, attr = text.split(".", 1)
    root = resolve(scope, module_name, following)
    if root.kind == "alias" and root.target:
        return Resolution("member", qualname=attr, target=root.target)
    return Resolution("value")


def _outcome(binders: list[Binder], following: frozenset[int] = frozenset()) -> Resolution:
    """§4.2's outcome table, for the binders of one name in its resolving scope."""
    distinct: dict[tuple[str | int | None, ...], Binder] = {}
    for binder in binders:
        if binder.kind in ("def", "class"):
            key: tuple[str | int | None, ...] = ("def", binder.qualname)
        elif binder.kind == "import":
            key = ("import", binder.import_kind, binder.target)
        elif binder.origin is not None and binder.origin[0] in ("name", "attr"):
            key = ("alias", binder.origin[0], binder.origin[1], id(binder.origin[2]))
        else:
            key = ("value",)
        distinct.setdefault(key, binder)
    if len(distinct) == 1:
        (binder,) = distinct.values()
        if binder.kind in ("def", "class"):
            return Resolution("def", qualname=binder.qualname, module_level=binder.module_level)
        if binder.kind == "import" and binder.import_kind == "unresolved":
            # A module or a name of one, of a file the resolver could not
            # reach: no local value, so no method is guessed for `m.f()`, and
            # not external, so the call stays an unbound edge that is counted.
            return Resolution("ambiguous-import")
        if binder.kind == "import" and binder.import_kind is not None and binder.import_kind != "unknown":
            return Resolution(binder.import_kind, target=binder.target)
        if binder.origin is not None and binder.origin[0] in ("name", "attr"):
            return _aliased(binder, binder.origin, following)
        return Resolution("value")
    # Unresolved imports of one name (`try: import ujson as json` /
    # `except ImportError: import json`) leave the repo whichever one runs. So
    # does an optional dependency (`except ImportError: X = None`): calling
    # `None` is an error, never repo code. (`None` alone is one distinct
    # binder, a value, so reaching here means some binder is not `None`.)
    if all((b.kind == "import" and b.import_kind == "external") or b.none_literal for b in binders):
        return Resolution("external")
    # Imports (and `None`) that disagree -- `import pkg` beside `import pkg.sub`,
    # or an in-repo module with an external fallback -- still name a MODULE, not
    # a local value: the receiver of `pkg.f()` is no instance, and name dispatch
    # must not guess a method for it (final review I1).
    if all(b.kind == "import" or b.none_literal for b in binders):
        return Resolution("ambiguous-import")
    return Resolution("value")


def _origin_receiver(how: str, name: str, scope: PyScope) -> Receiver | None:
    """What a value of this origin is, with the name it calls resolved in `scope`."""
    if how == "literal":
        return _BUILTIN_RECEIVER
    if how in ("name", "attr"):
        # An alias (#90) is the thing it names, not what that thing returns.
        return None
    found = resolve(scope, name)
    if found.kind == "none":
        # Bound nowhere in the file, so the name is the builtin's own -- unless
        # a star import is there to bind it out of sight.
        if name in _BUILTIN_TYPED_RESULTS and not _module_of(scope).star_import:
            return _BUILTIN_RECEIVER
        return None
    if how == "call" and found.kind in ("def", "symbol"):
        return Receiver(found)
    return None


def _held_by(binders: list[Binder]) -> Receiver | None:
    """What a local name holds, when every statement that binds it agrees.

    Flow is not followed: the binders of the name in its resolving scope are
    read together, so one that says nothing (a parameter, a loop target, an
    augmented assignment) or two that disagree leave the name unstated.
    `None` is skipped, because it has no method to call.
    """
    stated: set[Receiver] = set()
    for binder in binders:
        if binder.none_literal:
            continue
        found = _origin_receiver(*binder.origin) if binder.origin is not None else None
        if found is None:
            return None
        stated.add(found)
    return stated.pop() if len(stated) == 1 else None


def stated_receiver(node: Any, scope: PyScope) -> Receiver | None:
    """What the receiver of a member call is, where the source states it (#79).

    Stated means: a literal, a call of a bare name (`Beta()`, `open(p)`), a
    name that denotes a definition (`Beta.m()`), or a name bound only from
    those. A parameter, `self`, an attribute, a call on an attribute and a
    name the file binds nowhere are not stated, and None is returned for them.
    """
    node = _unparenthesized(node)
    if node is not None and node.type == "identifier":
        name = _text(node)
        home = resolving_scope(scope, name)
        if home is None:
            return None
        found = _outcome(home.binders[name])
        if found.kind in ("def", "symbol"):
            return Receiver(found)
        (only,) = home.binders[name] if len(home.binders[name]) == 1 else (None,)
        if only is not None and only.instance_of is not None:
            # A method's first parameter, bound nowhere else: an instance of
            # the class the method is written in (#73).
            return Receiver(_class_of(only.instance_of), walk="self")
        return _held_by(home.binders[name])
    if scope.parent is not None and _is_bare_super(node, scope):
        return Receiver(_class_of(scope.parent), walk="super")
    origin = _value_origin(node)
    return _origin_receiver(*origin, scope) if origin is not None else None


def _class_of(class_scope: PyScope) -> Resolution:
    """The class whose body `class_scope` is, as a bare name in the file denotes it."""
    parent = class_scope.parent
    return Resolution("def", qualname=class_scope.qualname, module_level=parent is not None and parent.kind == "module")


def _is_bare_super(node: Any, scope: PyScope) -> bool:
    """`super()` with no argument, written directly in a method, `super` being the builtin.

    With arguments the class is whatever they say. In a lambda, a nested
    function or a comprehension inside the method the call sits in another
    scope, and is left alone.
    """
    if node is None or node.type != "call" or _text(node.child_by_field_name("function")) != "super":
        return False
    arguments = node.child_by_field_name("arguments")
    if arguments is None or any(child.type != "comment" for child in arguments.named_children):
        return False
    if scope.kind != "function" or scope.parent is None or scope.parent.kind != "class":
        return False
    return resolve(scope, "super").kind == "none" and not _module_of(scope).star_import
