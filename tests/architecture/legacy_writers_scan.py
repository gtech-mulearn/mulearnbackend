"""The functions outside modules/contributions that write karma_activity_log or wallet (issue 0095).

An AST scan: it reads the code as written and imports nothing. It covers each Python file the
backend runs, leaving out modules/contributions (the tables' owner), test code (any tests/ folder,
test_*.py, *_tests.py and conftest.py) and alter-scripts/ (migrations already run). A function
writes a table when it:

- calls a write (save, delete, create, bulk_create, update, bulk_update, get_or_create,
  update_or_create, or their async forms) on the legacy model db.task.KarmaActivityLog or Wallet:
  on the model (imported in any form, or from apps.get_model), its manager or a queryset of it; on
  a name or ``self.<attribute>`` holding its rows or querysets, through list(), sorted(),
  get_object_or_404() and the like; on a view's ``self.model`` or ``self.get_queryset()``; or on a
  reverse relation to it, such as ``user.wallet_user``;
- holds, in a string (constant parts of concatenations and f-strings joined), the SQL of an INSERT,
  REPLACE, UPDATE ... SET, DELETE ... FROM or TRUNCATE whose target is the table: a table only read
  in its SELECT, VALUES or WHERE doesn't count, and a multi-table UPDATE or DELETE counts every table
  it names before its SET or WHERE.

A method is "Class.method" and a function defined in another "outer.inner": each write belongs to
the innermost one. What a name holds is followed through the whole function (closures included),
from the module's names and, for ``self.<attribute>``, from the class's other methods; code outside
any function is "<module>". A name is followed regardless of the order of statements, so rebinding
it to something else still counts.

Out of reach, so a reviewer still reads for them: a helper given a row or queryset without an
annotation, a writable ModelSerializer on the models, SQL that starts with a comment or a WITH
clause, and deletes Django's collector makes when a user or a task is deleted (on_delete): those
belong to the user's and the task's deletion flows.
"""

import ast
import re
from collections.abc import Iterable
from pathlib import Path

LEGACY_MODULE = "db.task"
MODELS = {"KarmaActivityLog": "karma_activity_log", "Wallet": "wallet"}
_SYNC_WRITES = {"save", "delete", "create", "bulk_create", "update", "bulk_update", "get_or_create", "update_or_create"}
WRITES = frozenset(_SYNC_WRITES | {f"a{name}" for name in _SYNC_WRITES})
# Manager and queryset methods that still answer rows or querysets of the model.
ROWS = frozenset(
    {
        "objects",
        "_default_manager",
        "_base_manager",
        "all",
        "filter",
        "exclude",
        "get",
        "aget",
        "first",
        "afirst",
        "last",
        "alast",
        "latest",
        "alatest",
        "earliest",
        "aearliest",
        "select_for_update",
        "select_related",
        "prefetch_related",
        "order_by",
        "annotate",
        "alias",
        "only",
        "defer",
        "using",
        "distinct",
        "reverse",
        "none",
        "union",
        "intersection",
        "difference",
        "extra",
        "iterator",
        "get_queryset",
        "get_object",
    }
)
# A write straight on a queryset may go through these too (values().update() writes); a name
# assigned from them holds plain data, whose update() is dict.update().
WRITE_THROUGH = frozenset({"values", "values_list"})
# Calls whose first argument's rows they answer.
PASS_THROUGH = frozenset({"list", "sorted", "reversed", "tuple", "set", "next", "iter", "get_object_or_404"})
# A view or serializer names its model with these class attributes.
CLASS_MODEL_ATTRIBUTES = frozenset({"model", "queryset"})
SKIPPED_FOLDERS = frozenset({".git", "venv", "node_modules", "__pycache__", "alter-scripts", "tests"})
OWNER = "modules/contributions/"
MODULE_SCOPE = "<module>"
_TABLE = re.compile(rf"\b({'|'.join(MODELS.values())})\b", re.IGNORECASE)
_STATEMENT = re.compile(r"(?:^|;)\s*(insert|replace|update|delete|truncate)\b(.*?)(?=;|\Z)", re.IGNORECASE | re.DOTALL)
# What makes each statement SQL rather than prose that starts with the same word.
_SQL_SHAPE = {
    "insert": re.compile(r"\b(?:into|values?|select|set)\b|\(", re.IGNORECASE),
    "replace": re.compile(r"\b(?:into|values?|select|set)\b|\(", re.IGNORECASE),
    "update": re.compile(r"\bset\b", re.IGNORECASE),
    "delete": re.compile(r"\bfrom\b", re.IGNORECASE),
    "truncate": re.compile(r"^\s+(?:table\s+)?`?(?:\w+`?\.`?)?\w+`?\s*$", re.IGNORECASE),
}
# Where each statement's target ends: tables named after it (in a SELECT, a VALUES list or a
# WHERE) are only read. A multi-table UPDATE or DELETE counts every table it names before its SET
# or WHERE, its USING clause included, since an alias there may stand for the table it changes.
_TARGET_END = {
    "insert": re.compile(r"\(|\b(?:values?|select|set|table|with)\b", re.IGNORECASE),
    "replace": re.compile(r"\(|\b(?:values?|select|set|table|with)\b", re.IGNORECASE),
    "update": re.compile(r"\bset\b", re.IGNORECASE),
    "delete": re.compile(r"\b(?:where|order|limit)\b", re.IGNORECASE),
}
_MENTIONS = re.compile(r"wallet|karma_?activity_?log", re.IGNORECASE)
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_DEFINITIONS = (*_FUNCTIONS, ast.ClassDef)


def is_scanned(relative: str) -> bool:
    *folders, name = relative.split("/")
    if relative.startswith(OWNER):
        return False
    if any(folder in SKIPPED_FOLDERS or folder.startswith(".") for folder in folders):
        return False
    return not (name.startswith("test_") or name.endswith("_tests.py") or name == "conftest.py")


def source_files(root: Path) -> Iterable[tuple[Path, str]]:
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        if is_scanned(relative):
            yield path, relative


def sql_tables(text: str) -> set[str]:
    """The tables an INSERT, REPLACE, UPDATE ... SET, DELETE ... FROM or TRUNCATE in ``text`` changes."""
    found = set()
    for verb, rest in _STATEMENT.findall(text):
        if _SQL_SHAPE[verb.lower()].search(rest):
            end = _TARGET_END[verb.lower()].search(rest) if verb.lower() in _TARGET_END else None
            target = rest[: end.start()] if end else rest  # TRUNCATE names only its target
            found |= {table.lower() for table in _TABLE.findall(target)}
    return found


def string_of(node: ast.AST) -> str | None:
    """The text of a string expression: a constant, an f-string's constant parts, or a + of them."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(part.value if isinstance(part, ast.Constant) else "{}" for part in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = string_of(node.left), string_of(node.right)
        if left is not None or right is not None:
            return (left or "") + (right or "")
    return None


def chain(node: ast.AST) -> list[str] | None:
    """The dotted names an expression is built on, through calls, subscripts and awaits:
    ``Wallet.objects.filter(x).first()`` -> ["Wallet", "objects", "filter", "first"]. None when it
    isn't built on a name."""
    names = []
    while True:
        if isinstance(node, ast.Call):
            node = node.func
        elif isinstance(node, ast.Await):
            node = node.value
        elif isinstance(node, ast.Subscript):
            node = node.value
        elif isinstance(node, ast.Attribute):
            names.append(node.attr)
            node = node.value
        elif isinstance(node, ast.Name):
            names.append(node.id)
            return names[::-1]
        else:
            return None


def own_nodes(node: ast.AST) -> list[ast.AST]:
    """The nodes in ``node``, without the insides of the functions and classes defined in it."""
    found, stack = [], list(ast.iter_child_nodes(node))
    while stack:
        child = stack.pop()
        found.append(child)
        if not isinstance(child, _DEFINITIONS):
            stack.extend(ast.iter_child_nodes(child))
    return found


def docstrings(tree: ast.Module) -> set[int]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, *_DEFINITIONS)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                found.add(id(first.value))
    return found


def legacy_models(tree: ast.Module, relative: str) -> dict[str, str]:
    """Each name or dotted path the file reaches a legacy model by, to the model's table."""
    found = {}
    package, _, module = LEGACY_MODULE.rpartition(".")
    if relative == f"{package}/{module}.py":
        found.update(MODELS)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            local = node.level == 1 and node.module == module and relative.startswith(f"{package}/")
            if (node.level == 0 and node.module == LEGACY_MODULE) or local:
                for alias in node.names:
                    if alias.name == "*":
                        found.update(MODELS)
                    elif alias.name in MODELS:
                        found[alias.asname or alias.name] = MODELS[alias.name]
            elif node.level == 0 and node.module == package:
                for alias in node.names:
                    if alias.name == module:
                        found.update({f"{alias.asname or module}.{m}": table for m, table in MODELS.items()})
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == LEGACY_MODULE:
                    root = alias.asname or alias.name
                    found.update({f"{root}.{m}": table for m, table in MODELS.items()})
    return found


def parameters(function: ast.AST) -> set[str]:
    arguments = function.args
    every = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs, arguments.vararg, arguments.kwarg]
    return {argument.arg for argument in every if argument is not None}


class _Scan:
    def __init__(self, tree: ast.Module, relative: str, related: dict[str, str]):
        self.models = legacy_models(tree, relative)
        self.related = related
        self.docstrings = docstrings(tree)
        self.writes: dict[str, set[str]] = {}

    def model_of(self, node: ast.AST) -> str | None:
        """apps.get_model("db", "Wallet") and the like: the table of the model it names."""
        if isinstance(node, ast.Call) and (chain(node.func) or [""])[-1] == "get_model":
            for argument in node.args:
                if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                    table = MODELS.get(argument.value.rpartition(".")[2])
                    if table:
                        return table
        return None

    def table_of(self, node: ast.AST, held: dict[str, str], through: frozenset[str] = ROWS) -> str | None:
        """The table an expression reaches: the model, its manager, a queryset or a row of it. Past
        the name that holds it, only queryset methods (``through``) count: ``wallet.user`` is a user."""
        if isinstance(node, ast.Subscript) and chain(node) is None:
            return self.holds(node.value, held)  # an item of a comprehension or a literal of rows
        attributes, inner = [], node
        while True:  # apps.get_model(...).objects.filter(...)
            table = self.model_of(inner)
            if table:
                return table if all(name in through for name in attributes) else None
            if isinstance(inner, ast.Call):
                inner = inner.func
            elif isinstance(inner, ast.Await):
                inner = inner.value
            elif isinstance(inner, ast.Attribute):
                attributes.append(inner.attr)
                inner = inner.value
            elif isinstance(inner, ast.Subscript):
                inner = inner.value
            else:
                break
        if isinstance(node, ast.Call):
            callee = chain(node.func) or []
            if callee and callee[-1] in PASS_THROUGH and len(callee) == 1 and node.args:
                return self.table_of(node.args[0], held, through)
            if callee and callee[-1] == "getattr" and len(node.args) >= 2:
                name = node.args[1]
                if isinstance(name, ast.Constant) and name.value in self.related:
                    return self.related[name.value]
        names = chain(node)
        if names is None:
            return None
        for end in range(len(names), 0, -1):
            path = ".".join(names[:end])
            table = self.models.get(path) or held.get(path)
            if table and all(name in through for name in names[end:]):
                return table
        for index, name in enumerate(names[1:], start=1):
            if name in self.related and all(rest in through for rest in names[index + 1 :]):
                return self.related[name]
        return None

    def holds(self, value: ast.AST, held: dict[str, str]) -> str | None:
        """The table whose rows (or querysets) a value assigned to a name holds."""
        if isinstance(value, ast.BoolOp):
            return next(filter(None, (self.holds(each, held) for each in value.values)), None)
        if isinstance(value, ast.IfExp):
            return self.holds(value.body, held) or self.holds(value.orelse, held)
        if isinstance(value, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            return self.holds(value.elt, held)
        if isinstance(value, ast.DictComp):
            return self.holds(value.value, held)
        if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
            return next(filter(None, (self.holds(each, held) for each in value.elts)), None)
        if isinstance(value, ast.Await):
            return self.holds(value.value, held)
        if not isinstance(value, (ast.Call, ast.Name, ast.Attribute, ast.Subscript)):
            return None
        return self.table_of(value, held)

    def annotated(self, annotation: ast.AST | None) -> str | None:
        """The table a parameter or name annotated with the model (Wallet, "Wallet", Wallet | None,
        Optional[Wallet], list[Wallet]) holds."""
        if annotation is None:
            return None
        for node in ast.walk(annotation):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                try:
                    found = self.annotated(ast.parse(node.value, mode="eval").body)
                except SyntaxError:
                    found = None
                if found:
                    return found
            elif isinstance(node, (ast.Name, ast.Attribute)):
                names = chain(node)
                table = names and self.models.get(".".join(names))
                if table:
                    return table
        return None

    def held_in(self, nodes: list[ast.AST], inherited: dict[str, str]) -> dict[str, str]:
        """What each name, or self.<attribute>, holds rows of in these nodes, until nothing more is found."""
        held = dict(inherited)
        while True:
            known = len(held)
            for node in nodes:
                if isinstance(node, ast.arg):
                    table = self.annotated(node.annotation)
                    if table:
                        held.setdefault(node.arg, table)
                    continue
                if isinstance(node, ast.AnnAssign):
                    table = self.annotated(node.annotation)
                    for name in bound(node.target) if table else ():
                        held.setdefault(name, table)
                if isinstance(node, ast.Assign):
                    pairs = [(target, node.value) for target in node.targets]
                elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                    pairs = [(node.target, node.value)]
                elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
                    pairs = [(node.target, node.iter)]
                elif isinstance(node, ast.withitem) and node.optional_vars is not None:
                    pairs = [(node.optional_vars, node.context_expr)]
                else:
                    continue
                for target, value in pairs:
                    table = self.holds(value, held)
                    for name in bound(target) if table else ():
                        held.setdefault(name, table)
            if len(held) == known:
                return held

    def visit(self, node: ast.AST, name: str, scope: list[str], inherited: dict[str, str]) -> None:
        """The writes of a function, the module or a class body, then of those defined in it."""
        if isinstance(node, _FUNCTIONS):
            # A function follows its names into the functions it defines, for their closures; its
            # own parameters hide the names they share.
            shadowed = {key: value for key, value in inherited.items() if key not in parameters(node)}
            held = self.held_in(list(ast.walk(node)), shadowed)
        elif isinstance(node, ast.ClassDef):
            held = self._class_names(node, inherited)
        else:
            held = self.held_in(own_nodes(node), inherited)
        for child in own_nodes(node):
            tables = set()
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) and child.func.attr in WRITES:
                table = self.table_of(child.func.value, held, ROWS | WRITE_THROUGH)
                tables = {table} if table else set()
            elif isinstance(child, (ast.Constant, ast.JoinedStr, ast.BinOp)) and id(child) not in self.docstrings:
                text = string_of(child)
                tables = sql_tables(text) if text else set()
            if tables:
                self.writes.setdefault(name, set()).update(tables)
        for child in own_nodes(node):
            if isinstance(child, _DEFINITIONS):
                inner = [*scope, child.name]
                self.visit(child, ".".join(inner), inner, held)

    def _class_names(self, node: ast.ClassDef, inherited: dict[str, str]) -> dict[str, str]:
        """The module's names, plus what the class's methods see on self: its model and queryset
        attributes, and each self.<attribute> any of its methods sets."""
        own = self.held_in(own_nodes(node), {})
        names = {key: value for key, value in inherited.items() if not key.startswith("self.")}
        for attribute in CLASS_MODEL_ATTRIBUTES & own.keys():
            names[f"self.{attribute}"] = own[attribute]
            names["self.get_queryset"] = own[attribute]
            names["self.get_object"] = own[attribute]
        methods = [child for child in node.body if isinstance(child, _FUNCTIONS)]
        across = self.held_in([each for method in methods for each in ast.walk(method)], names)
        names.update({key: value for key, value in across.items() if key.startswith("self.")})
        return names


def bound(target: ast.AST) -> list[str]:
    """The names an assignment binds: a name, self.<attribute>, or those in a tuple."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Attribute):
        names = chain(target)
        return [".".join(names)] if names else []
    if isinstance(target, (ast.Tuple, ast.List)):
        return [name for element in target.elts for name in bound(element)]
    if isinstance(target, ast.Starred):
        return bound(target.value)
    return []


def file_writers(source: str, relative: str, related: dict[str, str]) -> dict[str, set[str]]:
    """``{"path::Class.method": {table, ...}}`` for one file. ``related`` maps each reverse
    relation's accessor name (wallet_user) to its table."""
    if not _MENTIONS.search(source):
        return {}
    tree = ast.parse(source, filename=relative)
    scan = _Scan(tree, relative, related)
    scan.visit(tree, MODULE_SCOPE, [], {})
    return {f"{relative}::{name}": tables for name, tables in scan.writes.items()}


def writers(root: Path, related: dict[str, str]) -> dict[str, set[str]]:
    """Every function outside the owner that writes the tables, in the files under ``root``."""
    found = {}
    for path, relative in source_files(root):
        found.update(file_writers(path.read_text(encoding="utf-8-sig"), relative, related))
    return found
