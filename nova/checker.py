"""Static type checker for Nova.

The checker walks the AST, resolves every name, verifies operand types and
attaches the inferred type to each expression node (``node.type``).  Code
generation relies on those annotations.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from . import ast_nodes as ast
from .diagnostics import NovaError

NUMERIC = {"int", "float"}
TYPES = {"int", "float", "bool", "string", "error", "any"}
PRINTABLE = TYPES


def is_array_type(type_name: str) -> bool:
    return (
        isinstance(type_name, str)
        and type_name.endswith("[]")
        and type_name[:-2] in TYPES
    )


def array_base(type_name: str) -> str:
    return type_name[:-2]

INT_MIN = -(2 ** 63)
INT_MAX = 2 ** 63 - 1

COERCIONS = {("float", "int")}
ANY_SCALARS = {"int", "float", "bool", "string"}
NIL = "nil"


def is_assignable(expected: str, actual: str) -> bool:
    """Return whether ``actual`` may be stored where ``expected`` is required.

    ``any`` currently boxes only scalar values (int/float/bool/string); arrays
    have their own value representation and cannot be placed inside ``any``.
    """
    if expected == actual:
        return True
    if (expected, actual) in COERCIONS:
        return True
    if expected == "error" and actual == NIL:
        return True
    if expected == "any" and actual in ANY_SCALARS:
        return True
    return False

# Internal pseudo-types produced by calls.
VOID = "void"
MULTI = "multi"


@dataclass
class FunctionSig:
    name: str
    params: List[str] = field(default_factory=list)
    returns: List[str] = field(default_factory=list)
    variadic: bool = False
    owned: bool = False


def _always_returns(node: Any) -> bool:
    """Conservative check that a statement always executes ``return``."""
    if isinstance(node, ast.ReturnStmt):
        return True
    if isinstance(node, ast.Block):
        # Once a statement always returns, everything after it is unreachable.
        return any(_always_returns(statement) for statement in node.statements)
    if isinstance(node, ast.IfStmt):
        return (
            node.else_branch is not None
            and _always_returns(node.then_branch)
            and _always_returns(node.else_branch)
        )
    return False


class Checker:
    def __init__(self, path: str = "<input>") -> None:
        self.path = path
        self.scopes: List[Dict[str, str]] = [{}]
        self.functions: Dict[str, FunctionSig] = {}
        self.function_names: set = set()
        self.current_function: Optional[FunctionSig] = None
        self.loop_depth = 0
        self.global_types: Dict[str, str] = {}

    # -- helpers -----------------------------------------------------------
    def error(self, message: str, node: ast.Node, length: int | None = None) -> None:
        if length is None:
            length = self._node_length(node)
        raise NovaError(
            message,
            path=self.path,
            line=getattr(node, "line", None),
            col=getattr(node, "col", None),
            length=length,
        )

    @staticmethod
    def _node_length(node: ast.Node) -> int:
        if isinstance(node, ast.Var):
            return max(1, len(node.name))
        if isinstance(node, (ast.IntLit,)):
            return max(1, len(str(node.value)))
        if isinstance(node, ast.FloatLit):
            return max(1, len(str(node.value)))
        if isinstance(node, ast.StringLit):
            return max(1, len(node.value) + 2)
        if isinstance(node, ast.BoolLit):
            return 4 if node.value else 5
        if isinstance(node, ast.NilLit):
            return 3
        if isinstance(node, ast.Call):
            return max(1, len(node.name))
        if isinstance(node, ast.FuncDecl):
            return max(1, len(node.name))
        return 1

    def push_scope(self) -> None:
        self.scopes.append({})

    def pop_scope(self) -> None:
        self.scopes.pop()

    def declare(self, name: str, type_name: str, node: ast.Node) -> None:
        if name in self.scopes[-1]:
            self.error(
                f"variable '{name}' is already declared in this scope",
                node,
                len(name),
            )
        self.scopes[-1][name] = type_name

    def lookup(self, name: str, node: ast.Node) -> str:
        for scope in reversed(self.scopes):
            if name in scope:
                return scope[name]
        if name in self.function_names:
            call_hint = f"{name}(...)"
            self.error(
                f"function '{name}' is not a value; call it with parentheses: {call_hint}",
                node,
                len(name),
            )
        self.error(f"undefined variable '{name}'", node, len(name))
        raise AssertionError("unreachable")

    # -- entry point -------------------------------------------------------
    def check(self, program: ast.Program) -> ast.Program:
        self.collect_functions(program)
        self.function_names |= set(getattr(program, "function_names", ()))
        self.global_types = {
            statement.symbol: statement.type_name
            for statement in program.statements
            if isinstance(statement, ast.VarDecl) and statement.symbol
        }

        for statement in program.statements:
            if isinstance(statement, ast.VarDecl):
                init_type = self.require_value(statement.init)
                if not is_assignable(statement.type_name, init_type):
                    self.error(f"type mismatch: variable '{statement.name}' is declared as {statement.type_name}, but the initializer has type {init_type}", statement.init)
                statement.type = statement.type_name
                statement.init_type = init_type

        for statement in program.statements:
            if isinstance(statement, ast.FuncDecl) and not statement.external:
                self.check_function(statement)

        return program

    def collect_functions(self, program: ast.Program) -> None:
        for statement in program.statements:
            if not isinstance(statement, ast.FuncDecl):
                continue
            key = statement.symbol or statement.name
            if key in self.functions:
                self.error(
                    f"function '{statement.display_name or statement.name}' is already defined",
                    statement,
                    len(statement.name),
                )
            self.function_names.add(statement.name)
            self.functions[key] = FunctionSig(
                name=statement.display_name or statement.name,
                params=[param.type_name for param in statement.params],
                returns=list(statement.return_types),
                variadic=any(getattr(param, "variadic", False) for param in statement.params),
                owned=getattr(statement, "owned", False),
            )

    def check_function(self, node: ast.FuncDecl) -> None:
        if node.source_path:
            self.path = node.source_path
        signature = self.functions[node.symbol or node.name]
        self.current_function = signature
        self.loop_depth = 0

        self.push_scope()
        seen = set()
        for param in node.params:
            if param.name in seen:
                self.error(
                    f"duplicate parameter '{param.name}'",
                    param,
                    len(param.name),
                )
            seen.add(param.name)
            self.scopes[-1][param.name] = param.type_name

        self.check_statement(node.body)
        self.pop_scope()

        if node.return_types and not _always_returns(node.body):
            self.error(
                f"function '{signature.name}' may not return a value on every path",
                node,
                len(node.name),
            )

        self.current_function = None

    # -- statements --------------------------------------------------------
    def check_statement(self, node: ast.Node) -> None:
        if isinstance(node, ast.FuncDecl):
            return  # checked separately

        if isinstance(node, ast.VarDecl):
            declared = node.type_name
            if isinstance(node.init, ast.ArrayLit) and is_array_type(declared):
                node.init.expected_type = declared
            init_type = self.require_value(node.init)
            if not is_assignable(declared, init_type):
                self.error(
                    f"type mismatch: variable '{node.name}' is declared as {declared}, "
                    f"but the initializer has type {init_type}",
                    node.init,
                )
            node.type = declared
            node.init_type = init_type
            self.declare(node.name, declared, node)

        elif isinstance(node, ast.VarDeclMulti):
            if not isinstance(node.init, ast.Call):
                self.error(
                    "a multi-variable declaration must be initialized with a function call",
                    node.init,
                )

            self.check_expr(node.init)
            returns = list(node.init.return_types)
            call_name = node.init.display_name or node.init.name
            if len(returns) != len(node.bindings):
                self.error(
                    f"function '{call_name}' returns {len(returns)} value(s), "
                    f"but this declaration binds {len(node.bindings)}",
                    node.init,
                )

            for binding, return_type in zip(node.bindings, returns):
                if not is_assignable(binding.type_name, return_type):
                    self.error(
                        f"type mismatch: '{binding.name}' is declared as "
                        f"{binding.type_name}, but the function returns {return_type}",
                        node.init,
                    )
                self.declare(binding.name, binding.type_name, binding)

        elif isinstance(node, ast.Assign):
            declared = self.lookup(node.name, node)
            if isinstance(node.value, ast.ArrayLit) and is_array_type(declared):
                node.value.expected_type = declared
            value_type = self.require_value(node.value)
            if not is_assignable(declared, value_type):
                self.error(
                    f"type mismatch: cannot assign a value of type {value_type} "
                    f"to '{node.name}' of type {declared}",
                    node.value,
                )
            node.var_type = declared
            node.value_type = value_type

        elif isinstance(node, ast.IndexAssign):
            target_type = self.require_value(node.target)
            if not is_array_type(target_type):
                self.error(
                    f"cannot index a value of type {target_type}",
                    node.target,
                )
            element_type = array_base(target_type)
            index_type = self.require_value(node.index)
            if index_type != "int":
                self.error(
                    f"array index must be int, found {index_type}",
                    node.index,
                )
            value_type = self.require_value(node.value)
            if not is_assignable(element_type, value_type):
                self.error(
                    f"type mismatch: cannot assign a value of type {value_type} "
                    f"to an element of type {element_type}",
                    node.value,
                )
            node.target_type = target_type
            node.index_type = index_type
            node.value_type = value_type

        elif isinstance(node, ast.PrintStmt):
            for argument in node.args:
                argument_type = self.require_value(argument)
                if argument_type == NIL:
                    self.error("nil can only be used with an error value", argument)

        elif isinstance(node, ast.ExprStmt):
            self.check_expr(node.expr)

        elif isinstance(node, ast.ReturnStmt):
            if self.current_function is None:
                self.error("'return' outside of a function", node)

            expected = self.current_function.returns
            if len(node.values) != len(expected):
                self.error(
                    f"function '{self.current_function.name}' returns "
                    f"{len(expected)} value(s), but 'return' provides {len(node.values)}",
                    node,
                )

            for index, (value, expected_type) in enumerate(zip(node.values, expected)):
                if isinstance(value, ast.ArrayLit) and is_array_type(expected_type):
                    value.expected_type = expected_type
                if isinstance(value, ast.ArrayLit) and is_array_type(expected_type):
                    value.expected_type = expected_type
                actual = self.require_value(value)
                if not is_assignable(expected_type, actual):
                    self.error(
                        f"return value {index + 1} has type {actual}, "
                        f"expected {expected_type}",
                        value,
                    )

        elif isinstance(node, ast.Block):
            self.push_scope()
            for statement in node.statements:
                self.check_statement(statement)
            self.pop_scope()

        elif isinstance(node, ast.IfStmt):
            condition_type = self.require_value(node.condition)
            if condition_type != "bool":
                self.error(
                    f"if condition must be bool, found {condition_type}",
                    node.condition,
                )
            self.check_statement(node.then_branch)
            if node.else_branch is not None:
                self.check_statement(node.else_branch)

        elif isinstance(node, ast.WhileStmt):
            condition_type = self.require_value(node.condition)
            if condition_type != "bool":
                self.error(
                    f"while condition must be bool, found {condition_type}",
                    node.condition,
                )
            self.loop_depth += 1
            self.check_statement(node.body)
            self.loop_depth -= 1

        elif isinstance(node, ast.ForStmt):
            self.push_scope()
            if node.init is not None:
                self.check_statement(node.init)
            if node.condition is not None:
                condition_type = self.require_value(node.condition)
                if condition_type != "bool":
                    self.error(
                        f"for condition must be bool, found {condition_type}",
                        node.condition,
                    )
            if node.increment is not None:
                if isinstance(node.increment, ast.ExprStmt):
                    self.check_expr(node.increment.expr)
                elif isinstance(node.increment, (ast.Assign, ast.IndexAssign)):
                    self.check_statement(node.increment)
                else:
                    self.check_statement(node.increment)
            self.loop_depth += 1
            self.check_statement(node.body)
            self.loop_depth -= 1
            self.pop_scope()

        elif isinstance(node, ast.BreakStmt):
            if self.loop_depth == 0:
                self.error("'break' is only allowed inside a loop", node, 5)

        elif isinstance(node, ast.ContinueStmt):
            if self.loop_depth == 0:
                self.error("'continue' is only allowed inside a loop", node, 8)

        else:  # pragma: no cover - defensive
            raise RuntimeError(f"unhandled statement {type(node).__name__}")

    # -- expressions -------------------------------------------------------
    def require_value(self, node: Any) -> str:
        """Check an expression that must produce exactly one value."""
        type_name = self.check_expr(node)

        if type_name == VOID:
            if isinstance(node, ast.Call):
                self.error(
                    f"function '{node.display_name or node.name}' does not return a value",
                    node,
                )
            self.error("expression does not produce a value", node)

        if type_name == MULTI:
            if isinstance(node, ast.Call):
                count = len(node.return_types)
                call_name = node.display_name or node.name
                self.error(
                    f"function '{call_name}' returns {count} values; bind them with "
                    f"'var a: T, b: U = {call_name}(...)'",
                    node,
                )
            self.error("expression produces multiple values", node)

        return type_name

    def check_expr(self, node: Any) -> str:
        if isinstance(node, ast.IntLit):
            if not (INT_MIN <= node.value <= INT_MAX):
                self.error("integer literal does not fit into a 64-bit int", node)
            type_name = "int"

        elif isinstance(node, ast.FloatLit):
            type_name = "float"

        elif isinstance(node, ast.StringLit):
            type_name = "string"

        elif isinstance(node, ast.BoolLit):
            type_name = "bool"

        elif isinstance(node, ast.NilLit):
            type_name = NIL

        elif isinstance(node, ast.Var):
            try:
                type_name = self.lookup(node.name, node)
            except NovaError:
                if node.symbol and node.symbol in self.global_types:
                    type_name = self.global_types[node.symbol]
                else:
                    raise

        elif isinstance(node, ast.QualifiedVar):
            type_name = node.type_name

        elif isinstance(node, ast.Call):
            type_name = self.check_call(node)

        elif isinstance(node, ast.Unary):
            operand_type = self.require_value(node.operand)
            if node.op == "-":
                if operand_type not in NUMERIC:
                    self.error(
                        f"unary '-' expects int or float, found {operand_type}",
                        node.operand,
                    )
                type_name = operand_type
            else:  # '!'
                if operand_type != "bool":
                    self.error(
                        f"operator '!' expects bool, found {operand_type}",
                        node.operand,
                    )
                type_name = "bool"

        elif isinstance(node, ast.Binary):
            type_name = self.check_binary(node)

        elif isinstance(node, ast.ArrayLit):
            if node.elements:
                element_types = [self.require_value(element) for element in node.elements]
                unique = set(element_types)
                if len(unique) == 1:
                    element_type = next(iter(unique))
                elif unique <= {"int", "float"} and "float" in unique:
                    element_type = "float"
                elif len(unique) > 1 and unique <= set(TYPES):
                    element_type = "any"
                else:
                    self.error(
                        "array elements must all have the same type",
                        node.elements[1] if len(node.elements) > 1 else node.elements[0],
                    )
                    element_type = element_types[0]
                type_name = element_type + "[]"
            else:
                expected = getattr(node, "expected_type", None)
                if is_array_type(expected):
                    type_name = expected
                else:
                    type_name = "int[]"

        elif isinstance(node, ast.Index):
            target_type = self.require_value(node.target)
            if not is_array_type(target_type):
                self.error(
                    f"cannot index a value of type {target_type}",
                    node.target,
                )
            index_type = self.require_value(node.index)
            if index_type != "int":
                self.error(
                    f"array index must be int, found {index_type}",
                    node.index,
                )
            type_name = array_base(target_type)

        elif isinstance(node, ast.TypeAssert):
            target_type = self.require_value(node.target)
            type_name = node.type_name
            if target_type == "any":
                pass
            elif target_type == type_name:
                pass
            elif is_array_type(target_type) and is_array_type(type_name) and array_base(target_type) == array_base(type_name):
                pass
            else:
                self.error(
                    f"cannot assert a value of type {target_type} to {type_name}",
                    node,
                )

        else:  # pragma: no cover - defensive
            raise RuntimeError(f"unhandled expression {type(node).__name__}")

        node.type = type_name
        return type_name

    def check_call(self, node: ast.Call) -> str:
        if node.module == "errors" and node.name == "New":
            if len(node.args) != 1:
                self.error(
                    f"function 'errors.New' expects 1 argument(s), but {len(node.args)} were provided",
                    node,
                    len(node.name),
                )
            actual = self.require_value(node.args[0])
            if actual != "string":
                self.error(
                    f"argument 1 of 'errors.New' has type {actual}, expected string",
                    node.args[0],
                )
            node.arg_types = [actual]
            node.return_types = ["error"]
            return "error"

        if node.name == "Message" and (node.module is not None or node.receiver is not None):
            receiver_type = (self.require_value(node.receiver) if node.receiver is not None
                             else self.lookup(node.module, node))
            if receiver_type != "error":
                self.error(
                    f"method 'Message' is only defined for error, found {receiver_type}",
                    node,
                    len(node.name),
                )
            if node.args:
                self.error(
                    f"method 'Message' expects 0 argument(s), but {len(node.args)} were provided",
                    node,
                    len(node.name),
                )
            node.arg_types = ["error"]
            node.return_types = ["string"]
            return "string"

        if node.name == "len":
            if len(node.args) != 1:
                self.error(
                    "function 'len' expects 1 argument(s), "
                    f"but {len(node.args)} were provided",
                    node,
                    len(node.name),
                )
            actual = self.require_value(node.args[0])
            if not (is_array_type(actual) or actual == "string"):
                self.error(
                    f"function 'len' expects an array or string, found {actual}",
                    node.args[0],
                )
            node.arg_types = [actual]
            node.return_types = ["int"]
            return "int"

        if node.name == "type":
            if len(node.args) != 1:
                self.error(
                    "function 'type' expects 1 argument(s), "
                    f"but {len(node.args)} were provided",
                    node,
                    len(node.name),
                )
            actual = self.require_value(node.args[0])
            node.arg_types = [actual]
            node.return_types = ["string"]
            return "string"

        if node.name == "gc":
            if len(node.args) != 0:
                self.error(
                    "function 'gc' expects 0 argument(s), "
                    f"but {len(node.args)} were provided",
                    node,
                    len(node.name),
                )
            node.arg_types = []
            node.return_types = []
            return VOID

        key = node.symbol or node.name
        signature = self.functions.get(key)
        if signature is None:
            self.error(f"undefined function '{node.display_name or node.name}'", node, len(node.name))

        display = node.display_name or signature.name

        if signature.variadic:
            # A single array of the expected element type may be passed directly
            # to a variadic function, e.g. sum(xs) where xs: int[].
            if len(node.args) == 1:
                expected_array_type = signature.params[-1]
                argument = node.args[0]
                if isinstance(argument, ast.ArrayLit) and is_array_type(expected_array_type):
                    argument.expected_type = expected_array_type
                actual = self.require_value(argument)
                if actual == expected_array_type:
                    node.arg_types = [actual]
                    node.fixed_count = 1
                    node.variadic_count = 0
                    node.variadic_array_arg = True
                    node.return_types = list(signature.returns)
                    if not signature.returns:
                        return VOID
                    if len(signature.returns) == 1:
                        return signature.returns[0]
                    return MULTI

            fixed_count = len(signature.params) - 1
            if len(node.args) < fixed_count:
                self.error(
                    f"function '{display}' expects at least {fixed_count} argument(s), "
                    f"but {len(node.args)} were provided",
                    node,
                    len(node.name),
                )

            argument_types = []
            for index in range(fixed_count):
                expected = signature.params[index]
                argument = node.args[index]
                if isinstance(argument, ast.ArrayLit) and is_array_type(expected):
                    argument.expected_type = expected
                actual = self.require_value(argument)
                if not is_assignable(expected, actual):
                    self.error(
                        f"argument {index + 1} of '{display}' has type {actual}, "
                        f"expected {expected}",
                        argument,
                    )
                argument_types.append(actual)

            element_type = array_base(signature.params[-1]) if signature.params else "any"
            for index in range(fixed_count, len(node.args)):
                argument = node.args[index]
                if isinstance(argument, ast.ArrayLit) and is_array_type(element_type + "[]"):
                    argument.expected_type = element_type + "[]"
                actual = self.require_value(argument)
                if not is_assignable(element_type, actual):
                    self.error(
                        f"argument {index + 1} of '{display}' has type {actual}, "
                        f"expected {element_type}",
                        argument,
                    )
                argument_types.append(actual)

            node.fixed_count = fixed_count
            node.variadic_count = len(node.args) - fixed_count
        else:
            if len(node.args) != len(signature.params):
                self.error(
                    f"function '{display}' expects {len(signature.params)} argument(s), "
                    f"but {len(node.args)} were provided",
                    node,
                    len(node.name),
                )

            argument_types = []
            for index, (argument, expected) in enumerate(zip(node.args, signature.params)):
                if isinstance(argument, ast.ArrayLit) and is_array_type(expected):
                    argument.expected_type = expected
                actual = self.require_value(argument)
                if not is_assignable(expected, actual):
                    self.error(
                        f"argument {index + 1} of '{display}' has type {actual}, "
                        f"expected {expected}",
                        argument,
                    )
                argument_types.append(actual)

            node.fixed_count = len(signature.params)
            node.variadic_count = 0

        node.arg_types = argument_types
        node.return_types = list(signature.returns)

        if not signature.returns:
            return VOID
        if len(signature.returns) == 1:
            return signature.returns[0]
        return MULTI

    def check_binary(self, node: ast.Binary) -> str:
        left = self.require_value(node.left)
        right = self.require_value(node.right)
        op = node.op

        if is_array_type(left) or is_array_type(right) or left == "any" or right == "any":
            self.error(
                "arrays and 'any' cannot be used in this operation",
                node,
            )

        if op in ("+", "-", "*", "/", "%"):
            if op == "+" and left == "string" and right == "string":
                return "string"
            if left in NUMERIC and right in NUMERIC:
                return "float" if "float" in (left, right) else "int"
            self.error(
                f"operator '{op}' is not defined for {left} and {right}",
                node,
                len(op),
            )

        if op in ("<", "<=", ">", ">="):
            if left in NUMERIC and right in NUMERIC:
                return "bool"
            self.error(
                f"operator '{op}' expects numbers, found {left} and {right}",
                node,
                len(op),
            )

        if op in ("==", "!="):
            if {left, right} == {"error", NIL}:
                return "bool"
            if left == right or (left in NUMERIC and right in NUMERIC):
                return "bool"
            self.error(
                f"cannot compare {left} with {right}",
                node,
                len(op),
            )

        if op in ("&&", "||"):
            if left == "bool" and right == "bool":
                return "bool"
            self.error(
                f"operator '{op}' expects bool operands, found {left} and {right}",
                node,
                len(op),
            )

        raise AssertionError("unreachable")  # pragma: no cover


def check(program: ast.Program, path: str = "<input>") -> ast.Program:
    return Checker(path).check(program)
