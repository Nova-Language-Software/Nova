"""Recursive-descent parser for Nova."""
from __future__ import annotations

from typing import List

from . import ast_nodes as ast
from .diagnostics import NovaError
from .lexer import Token

TYPE_KEYWORDS = {"int", "float", "bool", "string", "error"}


def describe(token: Token) -> str:
    if token.kind == "eof":
        return "end of file"
    if token.kind == "ident":
        return f"identifier '{token.value}'"
    if token.kind == "string_lit":
        return "string literal"
    if token.kind == "int_lit":
        return f"integer literal {token.value}"
    if token.kind == "float_lit":
        return f"float literal {token.value}"
    return f"'{token.kind}'"


class Parser:
    PRECEDENCE = {
        "||": 1,
        "&&": 2,
        "==": 3,
        "!=": 3,
        "<": 4,
        "<=": 4,
        ">": 4,
        ">=": 4,
        "+": 5,
        "-": 5,
        "*": 6,
        "/": 6,
        "%": 6,
    }

    def __init__(self, tokens: List[Token], path: str = "<input>") -> None:
        self.tokens = tokens
        self.pos = 0
        self.path = path

    # -- token helpers -----------------------------------------------------
    def peek(self, offset: int = 0) -> Token:
        index = min(self.pos + offset, len(self.tokens) - 1)
        return self.tokens[index]

    def at(self, kind: str) -> bool:
        return self.peek().kind == kind

    def advance(self) -> Token:
        token = self.peek()
        if self.pos < len(self.tokens) - 1:
            self.pos += 1
        return token

    def error(self, message: str, token: Token | None = None,
              length: int | None = None) -> None:
        token = token or self.peek()
        raise NovaError(
            message,
            path=self.path,
            line=token.line,
            col=token.col,
            length=max(1, token.length) if length is None else length,
        )

    def expect(self, kind: str, what: str | None = None) -> Token:
        if not self.at(kind):
            self.error(f"expected {what or repr(kind)}, found {describe(self.peek())}")
        return self.advance()

    # -- program -----------------------------------------------------------
    def parse(self) -> ast.Program:
        if not self.at("package"):
            self.error("a Nova file must start with 'package <name>'")
        self.advance()
        package = self.expect("ident", "a package name")

        imports: List[ast.ImportDecl] = []
        while self.at("import"):
            imports.extend(self.import_decl())

        statements = []
        while not self.at("eof"):
            if self.at("public") and self.peek(1).kind == "var":
                self.advance()
                declaration = self.var_decl()
                declaration.public = True
                statements.append(declaration)
            elif self.at("var"):
                statements.append(self.var_decl())
            elif self.at("public") or self.at("func") or self.at("extern"):
                statements.append(self.func_decl())
            elif self.at("import"):
                self.error("imports must appear before function declarations")
            elif self.at("package"):
                self.error("only one package declaration is allowed")
            else:
                self.error(
                    "only package, import, func and var declarations are allowed "
                    "at the top level; put statements in 'func main() -> void'"
                )

        return ast.Program(
            package=package.value,
            imports=imports,
            statements=statements,
            line=1,
            col=1,
        )

    def import_decl(self) -> List[ast.ImportDecl]:
        self.expect("import")
        imports: List[ast.ImportDecl] = []

        if self.at("{"):
            self.advance()
            while not self.at("}"):
                if self.at("eof"):
                    self.error("unterminated import group: missing '}'")
                imports.append(self.import_entry())
                if self.at(","):
                    self.advance()
            self.expect("}")
            return imports

        imports.append(self.import_entry())
        return imports

    def import_entry(self) -> ast.ImportDecl:
        path = self.expect("string_lit", "an import path")
        alias = None
        if self.at("as"):
            self.advance()
            alias = self.expect("ident", "an import alias")
        return ast.ImportDecl(
            path=path.value,
            alias=alias.value if alias else None,
            line=path.line,
            col=path.col,
        )

    def statement(self) -> ast.Node:
        if self.at("ident") and self.peek().value == "Return":
            self.error("'Return' is not a keyword: Nova keywords are lowercase, use 'return'")
        if self.at("var"):
            node = self.var_decl()
        elif self.at("print"):
            node = self.print_stmt()
        elif self.at("if"):
            node = self.if_stmt()
        elif self.at("while"):
            node = self.while_stmt()
        elif self.at("for"):
            node = self.for_stmt()
        elif self.at("break"):
            keyword = self.expect("break")
            node = ast.BreakStmt(line=keyword.line, col=keyword.col)
        elif self.at("continue"):
            keyword = self.expect("continue")
            node = ast.ContinueStmt(line=keyword.line, col=keyword.col)
        elif self.at("return"):
            node = self.return_stmt()
        elif self.at("func"):
            self.error("functions can only be declared at the top level")
        elif self.at("public"):
            self.error("'public' is only allowed on top-level functions and variables")
        elif self.at("extern"):
            self.error("'extern' is only allowed on top-level functions")
        elif self.at("import") or self.at("package"):
            self.error("imports and package declarations must be at the top level")
        elif self.at("{"):
            node = self.block()
        else:
            node = self.expr_stmt()

        if self.at(";"):
            self.advance()
        return node

    def func_decl(self) -> ast.FuncDecl:
        public = False
        external = False
        if self.at("public"):
            self.advance()
            public = True
        if self.at("extern"):
            self.advance()
            external = True
        keyword = self.expect("func")
        name = self.expect("ident", "a function name")
        self.expect("(", "'(' after the function name")

        params = []
        if not self.at(")"):
            params.append(self.param())
            while self.at(","):
                self.advance()
                params.append(self.param())
        self.expect(")", "')' to close the parameter list")

        self.expect("->", "'->' and the return type")
        return_types, owned = self.return_types()

        if owned:
            if not external:
                self.error("'owned' is only allowed on extern functions", keyword)
            if return_types != ["string"]:
                self.error("'owned' requires a single string return type", keyword)

        c_name = ""
        if external:
            if self.at("as"):
                self.advance()
                alias = self.expect("string_lit", "a C function name")
                if not alias.value:
                    self.error("C function name must not be empty", alias)
                c_name = alias.value
            if self.at("{"):
                self.error("extern functions cannot have a body")
            body = None
            if self.at(";"):
                self.advance()
        else:
            body = self.require_block("function")

        return ast.FuncDecl(
            name=name.value,
            params=params,
            return_types=return_types,
            body=body,
            public=public,
            external=external,
            c_name=c_name,
            line=keyword.line,
            col=keyword.col,
            name_line=name.line,
            name_col=name.col,
            owned=owned,
        )

    def param(self) -> ast.Param:
        name = self.expect("ident", "a parameter name")
        self.expect(":", "':' after the parameter name")
        type_name = self.parse_type()
        variadic = False
        if self.at("."):
            if not (self.peek(1).kind == "." and self.peek(2).kind == "."):
                self.error("expected '...' after a variadic parameter type")
            self.advance()
            self.advance()
            self.advance()
            variadic = True
            if not type_name.endswith("[]"):
                type_name += "[]"
        return ast.Param(
            name=name.value,
            type_name=type_name,
            line=name.line,
            col=name.col,
            variadic=variadic,
        )

    def return_types(self):
        if self.at("void"):
            self.advance()
            return [], False

        owned = False
        if self.at("owned"):
            self.advance()
            owned = True
        types = [self.parse_type()]
        if self.at("owned"):
            self.advance()
            owned = True
        while self.at(","):
            self.advance()
            types.append(self.parse_type())
            if self.at("owned"):
                self.advance()
                owned = True
        return types, owned

    def return_stmt(self) -> ast.ReturnStmt:
        keyword = self.expect("return")
        values = []
        if not self.at("}") and not self.at("eof") and not self.at(";"):
            values.append(self.expression())
            while self.at(","):
                self.advance()
                values.append(self.expression())
        return ast.ReturnStmt(values=values, line=keyword.line, col=keyword.col)

    def var_decl(self) -> ast.Node:
        keyword = self.expect("var")
        bindings = [self.binding()]

        while self.at(","):
            self.advance()
            bindings.append(self.binding())

        self.expect(
            "=",
            "'=' and an initial value"
            + (f" for '{bindings[0].name}'" if len(bindings) == 1 else ""),
        )
        init = self.expression()

        if len(bindings) == 1:
            binding = bindings[0]
            return ast.VarDecl(
                name=binding.name,
                type_name=binding.type_name,
                init=init,
                line=keyword.line,
                col=keyword.col,
                name_line=binding.line,
                name_col=binding.col,
            )

        return ast.VarDeclMulti(
            bindings=bindings,
            init=init,
            line=keyword.line,
            col=keyword.col,
        )

    def binding(self) -> ast.Param:
        name = self.expect("ident", "a variable name")
        self.expect(":", "':' after the variable name")
        type_name = self.parse_type()
        return ast.Param(
            name=name.value,
            type_name=type_name,
            line=name.line,
            col=name.col,
        )

    def parse_type(self) -> str:
        token = self.peek()
        if token.kind not in TYPE_KEYWORDS and not (
            token.kind == "ident" and token.value == "any"
        ):
            self.error(
                f"expected a type (int, float, bool, string, error or any), found {describe(token)}",
                token,
            )
        self.advance()
        type_name = "any" if token.kind == "ident" else token.kind
        while self.at("["):
            self.advance()
            self.expect("]", "']' after '[' in an array type")
            type_name += "[]"
        return type_name

    def print_stmt(self) -> ast.PrintStmt:
        keyword = self.expect("print")
        self.expect("(", "'(' after 'print'")
        args = []
        if not self.at(")"):
            args.append(self.expression())
            while self.at(","):
                self.advance()
                args.append(self.expression())
        self.expect(")", "')' to close the argument list")
        return ast.PrintStmt(args=args, line=keyword.line, col=keyword.col)

    def if_stmt(self) -> ast.IfStmt:
        keyword = self.expect("if")
        self.expect("(", "'(' after 'if'")
        condition = self.expression()
        self.expect(")", "')'")
        then_branch = self.require_block("if")
        else_branch = None
        if self.at("else"):
            self.advance()
            if self.at("if"):
                else_branch = self.if_stmt()
            else:
                else_branch = self.require_block("else")
        return ast.IfStmt(
            condition=condition,
            then_branch=then_branch,
            else_branch=else_branch,
            line=keyword.line,
            col=keyword.col,
        )

    def while_stmt(self) -> ast.WhileStmt:
        keyword = self.expect("while")
        self.expect("(", "'(' after 'while'")
        condition = self.expression()
        self.expect(")", "')'")
        body = self.require_block("while")
        return ast.WhileStmt(
            condition=condition,
            body=body,
            line=keyword.line,
            col=keyword.col,
        )

    def for_stmt(self) -> ast.ForStmt:
        keyword = self.expect("for")
        self.expect("(", "'(' after 'for'")

        init = None
        if not self.at(";"):
            if self.at("var"):
                init = self.var_decl()
            else:
                expr = self.expression()
                if self.at("="):
                    self.advance()
                    value = self.expression()
                    if isinstance(expr, ast.Var):
                        init = ast.Assign(
                            name=expr.name, value=value, line=expr.line, col=expr.col
                        )
                    elif isinstance(expr, ast.Index):
                        init = ast.IndexAssign(
                            target=expr.target,
                            index=expr.index,
                            value=value,
                            line=expr.line,
                            col=expr.col,
                        )
                    else:
                        self.error("invalid assignment target", expr)
                else:
                    init = ast.ExprStmt(expr=expr, line=expr.line, col=expr.col)

        self.expect(";", "';' after the for-loop initializer")

        condition = None
        if not self.at(";"):
            condition = self.expression()
        self.expect(";", "';' after the for-loop condition")

        increment = None
        if not self.at(")"):
            expr = self.expression()
            if self.at("="):
                self.advance()
                value = self.expression()
                if isinstance(expr, ast.Var):
                    increment = ast.Assign(
                        name=expr.name, value=value, line=expr.line, col=expr.col
                    )
                elif isinstance(expr, ast.Index):
                    increment = ast.IndexAssign(
                        target=expr.target,
                        index=expr.index,
                        value=value,
                        line=expr.line,
                        col=expr.col,
                    )
                else:
                    self.error("invalid assignment target", expr)
            else:
                increment = ast.ExprStmt(expr=expr, line=expr.line, col=expr.col)

        self.expect(")", "')' to close the for-loop header")
        body = self.require_block("for")
        return ast.ForStmt(
            init=init,
            condition=condition,
            increment=increment,
            body=body,
            line=keyword.line,
            col=keyword.col,
        )

    def require_block(self, keyword: str) -> ast.Block:
        if not self.at("{"):
            self.error(f"expected '{{' to start the {keyword} body")
        return self.block()

    def block(self) -> ast.Block:
        opening = self.expect("{")
        statements = []
        while not self.at("}"):
            if self.at("eof"):
                self.error("unterminated block: missing '}'", opening)
            statements.append(self.statement())
        self.expect("}")
        return ast.Block(statements=statements, line=opening.line, col=opening.col)

    def expr_stmt(self) -> ast.Node:
        start = self.peek()
        expr = self.expression()

        if self.at("="):
            self.advance()
            value = self.expression()
            if isinstance(expr, ast.Var):
                return ast.Assign(name=expr.name, value=value, line=start.line, col=start.col)
            if isinstance(expr, ast.Index):
                return ast.IndexAssign(
                    target=expr.target,
                    index=expr.index,
                    value=value,
                    line=start.line,
                    col=start.col,
                )
            self.error("invalid assignment target", start)

        return ast.ExprStmt(expr=expr, line=start.line, col=start.col)

    # -- expressions -------------------------------------------------------
    def expression(self) -> ast.Node:
        return self.binary(1)

    def binary(self, min_precedence: int) -> ast.Node:
        left = self.unary()

        while True:
            kind = self.peek().kind
            op = {"and": "&&", "or": "||"}.get(kind, kind)
            precedence = self.PRECEDENCE.get(op)
            if precedence is None or precedence < min_precedence:
                break

            operator = self.advance()
            right = self.binary(precedence + 1)
            left = ast.Binary(
                op=op,
                left=left,
                right=right,
                line=operator.line,
                col=operator.col,
            )

        return left

    def unary(self) -> ast.Node:
        token = self.peek()
        if token.kind == "-":
            self.advance()
            operand = self.unary()
            # Fold a leading minus into an integer literal so that
            # ``-9223372036854775808`` is representable as INT64_MIN.
            if isinstance(operand, ast.IntLit):
                return ast.IntLit(
                    value=-operand.value,
                    line=token.line,
                    col=token.col,
                )
            return ast.Unary(
                op="-",
                operand=operand,
                line=token.line,
                col=token.col,
            )
        if token.kind in ("!", "not"):
            self.advance()
            return ast.Unary(
                op="!",
                operand=self.unary(),
                line=token.line,
                col=token.col,
            )
        return self.primary()

    def primary(self) -> ast.Node:
        node = self._primary()
        while True:
            if self.at("["):
                opening = self.advance()
                index = self.expression()
                self.expect("]", "']' to close the index expression")
                node = ast.Index(target=node, index=index, line=opening.line, col=opening.col)
            elif self.at(".") and self.peek(1).kind == "(":
                self.advance()
                opening = self.advance()
                type_name = self.parse_type()
                self.expect(")", "')' to close the type assertion")
                node = ast.TypeAssert(target=node, type_name=type_name, line=opening.line, col=opening.col)
            elif self.at(".") and self.peek(1).kind == "ident" and self.peek(2).kind == "(":
                self.advance()
                member = self.advance()
                args = self.arguments()
                node = ast.Call(name=member.value, args=args, receiver=node,
                                line=member.line, col=member.col, name_line=member.line,
                                name_col=member.col)
            else:
                break
        return node

    def _primary(self) -> ast.Node:
        token = self.peek()

        if token.kind == "[":
            opening = self.advance()
            elements = []
            if not self.at("]"):
                elements.append(self.expression())
                while self.at(","):
                    self.advance()
                    elements.append(self.expression())
            self.expect("]", "']' to close the array literal")
            return ast.ArrayLit(elements=elements, line=opening.line, col=opening.col)

        if token.kind == "int_lit":
            self.advance()
            return ast.IntLit(value=token.value, line=token.line, col=token.col)
        if token.kind == "float_lit":
            self.advance()
            return ast.FloatLit(value=token.value, line=token.line, col=token.col)
        if token.kind == "string_lit":
            self.advance()
            return ast.StringLit(value=token.value, line=token.line, col=token.col)
        if token.kind == "true":
            self.advance()
            return ast.BoolLit(value=True, line=token.line, col=token.col)
        if token.kind == "false":
            self.advance()
            return ast.BoolLit(value=False, line=token.line, col=token.col)
        if token.kind == "nil":
            self.advance()
            return ast.NilLit(line=token.line, col=token.col)
        if token.kind == "ident":
            self.advance()
            if self.at(".") and self.peek(1).kind != "(":
                self.advance()
                member = self.expect("ident", "a function name after '.'")
                if self.at("("):
                    args = self.arguments()
                    return ast.Call(name=member.value, module=token.value, args=args,
                                    line=token.line, col=token.col, name_line=member.line,
                                    name_col=member.col)
                return ast.QualifiedVar(module=token.value, name=member.value,
                                        line=token.line, col=token.col)
            if self.at("("):
                args = self.arguments()
                return ast.Call(
                    name=token.value,
                    args=args,
                    line=token.line,
                    col=token.col,
                    name_line=token.line,
                    name_col=token.col,
                )
            return ast.Var(name=token.value, line=token.line, col=token.col)
        if token.kind == "(":
            self.advance()
            expression = self.expression()
            self.expect(")", "')' to close the expression")
            return expression

        self.error(f"unexpected {describe(token)}", token)

    def arguments(self) -> List[ast.Node]:
        self.expect("(")
        args = []
        if not self.at(")"):
            args.append(self.expression())
            while self.at(","):
                self.advance()
                args.append(self.expression())
        self.expect(")", "')' to close the argument list")
        return args


def parse(tokens: List[Token], path: str = "<input>") -> ast.Program:
    return Parser(tokens, path).parse()
