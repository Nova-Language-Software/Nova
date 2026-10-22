"""LLVM IR code generation for Nova (via llvmlite)."""
from __future__ import annotations

from typing import Any, Dict, List, Tuple

import llvmlite.ir as ir

from . import ast_nodes as ast


def _collect_var_decls(statements: List[Any]) -> List[Any]:
    found: List[Any] = []
    for statement in statements:
        if isinstance(statement, (ast.VarDecl, ast.VarDeclMulti)):
            found.append(statement)
        elif isinstance(statement, ast.Block):
            found.extend(_collect_var_decls(statement.statements))
        elif isinstance(statement, ast.IfStmt):
            found.extend(_collect_var_decls(statement.then_branch.statements))
            other = statement.else_branch
            if isinstance(other, ast.IfStmt):
                found.extend(_collect_var_decls([other]))
            elif isinstance(other, ast.Block):
                found.extend(_collect_var_decls(other.statements))
        elif isinstance(statement, ast.WhileStmt):
            found.extend(_collect_var_decls(statement.body.statements))
        elif isinstance(statement, ast.ForStmt):
            if isinstance(statement.init, (ast.VarDecl, ast.VarDeclMulti)):
                found.append(statement.init)
            found.extend(_collect_var_decls(statement.body.statements))
    return found


class CodeGenerator:
    """Lowers a type-checked AST to LLVM IR.

    Variables live in allocas created in the entry block, so the LLVM
    optimiser can promote them to SSA registers (mem2reg).
    """

    def __init__(self, module_name: str = "nova", triple: str | None = None) -> None:
        self.module = ir.Module(name=module_name)
        if triple:
            self.module.triple = triple

        self.i1 = ir.IntType(1)
        self.i8 = ir.IntType(8)
        self.i32 = ir.IntType(32)
        self.i64 = ir.IntType(64)
        self.f64 = ir.DoubleType()
        self.ptr = ir.PointerType(self.i8)
        self.void = ir.VoidType()

        self.builder: ir.IRBuilder | None = None
        self.functions: Dict[str, ir.Function] = {}
        self.function_decls: Dict[str, ast.FuncDecl] = {}
        self.current_function: ast.FuncDecl | None = None

        self.slots: Dict[int, ir.AllocaInstr] = {}
        self.multi_slots: Dict[int, List[ir.AllocaInstr]] = {}
        self.scopes: List[Dict[str, ir.AllocaInstr]] = []
        self.loop_stack: List[Tuple[ir.BasicBlock, ir.BasicBlock]] = []
        self.string_globals: Dict[str, ir.GlobalVariable] = {}
        self.global_slots: Dict[str, ir.GlobalVariable] = {}

        self._declare_runtime()

    # -- runtime declarations ---------------------------------------------
    def _declare_runtime(self) -> None:
        def declare(name: str, result: ir.Type, params: List[ir.Type]) -> ir.Function:
            return ir.Function(self.module, ir.FunctionType(result, params), name)

        self.printers = {
            "int": declare("nova_print_i64", self.void, [self.i64]),
            "float": declare("nova_print_f64", self.void, [self.f64]),
            "bool": declare("nova_print_bool", self.void, [self.i32]),
            "string": declare("nova_print_str", self.void, [self.ptr]),
        }
        self.printers["error"] = self.printers["string"]
        self.print_space = declare("nova_print_space", self.void, [])
        self.print_nl = declare("nova_print_nl", self.void, [])
        self.nova_init_console = declare("nova_init_console", self.void, [])
        self.str_concat = declare("nova_str_concat", self.ptr, [self.ptr, self.ptr])
        self.str_eq = declare("nova_str_eq", self.i32, [self.ptr, self.ptr])
        self.error_new = declare("nova_error_new", self.ptr, [self.ptr])
        self.error_message = declare("nova_error_message", self.ptr, [self.ptr])
        self.int_add = declare("nova_int_add", self.i64, [self.i64, self.i64])
        self.int_sub = declare("nova_int_sub", self.i64, [self.i64, self.i64])
        self.int_mul = declare("nova_int_mul", self.i64, [self.i64, self.i64])
        self.int_div = declare("nova_int_div", self.i64, [self.i64, self.i64])
        self.int_mod = declare("nova_int_mod", self.i64, [self.i64, self.i64])
        self.int_neg = declare("nova_int_neg", self.i64, [self.i64])
        self.nova_alloc = declare("nova_alloc", self.ptr, [self.i64, self.i32])
        self.nova_gc = declare("nova_gc", self.void, [])
        self.strlen = declare("strlen", self.i64, [self.ptr])
        self.print_any = declare("nova_print_any", self.void, [self.llvm_type("any")])
        self.type_name = declare("nova_type_name", self.ptr, [self.llvm_type("any")])
        self.own_string = declare("nova_own_string", self.ptr, [self.ptr])
        self.any_to_int = declare("nova_any_to_int", self.i64, [self.llvm_type("any")])
        self.any_to_float = declare("nova_any_to_float", self.f64, [self.llvm_type("any")])
        self.any_to_bool = declare("nova_any_to_bool", self.i32, [self.llvm_type("any")])
        self.any_to_string = declare("nova_any_to_string", self.ptr, [self.llvm_type("any")])

    # -- public API --------------------------------------------------------
    def generate(self, program: ast.Program) -> str:
        functions = [s for s in program.statements if isinstance(s, ast.FuncDecl)]
        globals_ = [s for s in program.statements if isinstance(s, ast.VarDecl)]

        for declaration in globals_:
            slot = ir.GlobalVariable(self.module, self.llvm_type(declaration.type_name), declaration.symbol)
            slot.linkage = "internal"
            slot.initializer = ir.Constant(self.llvm_type(declaration.type_name), None)
            self.global_slots[declaration.symbol] = slot

        self._declare_functions(functions)

        # The user entry point has signature ``void()``; the native entry point
        # must be ``i32()``.  Emit a tiny C-compatible wrapper around it.
        function_type = ir.FunctionType(self.i32, [])
        main = ir.Function(self.module, function_type, name="main")
        entry = main.append_basic_block("entry")
        self.builder = ir.IRBuilder(entry)
        self._reset_function_state()
        self.current_function = None
        self.builder.call(self.nova_init_console, [])

        for declaration in globals_:
            value = self.coerce(self.expr(declaration.init), declaration.init_type, declaration.type_name)
            self.builder.store(value, self.global_slots[declaration.symbol])

        entry_symbol = program.entry_symbol
        if not entry_symbol or entry_symbol not in self.functions:
            raise RuntimeError("program has no valid entry point")
        entry_function = self.functions[entry_symbol]
        self.builder.call(entry_function, [])
        self.builder.ret(ir.Constant(self.i32, 0))

        for decl in functions:
            if not decl.external:
                self.generate_function(decl)

        # Make variable accesses volatile so conservative garbage collection can
        # find live heap references on the stack instead of losing them to
        # mem2reg/optimisation.
        ir_text = str(self.module)
        ir_text = ir_text.replace(" load ", " load volatile ")
        ir_text = ir_text.replace(" store ", " store volatile ")
        return ir_text

    def _declare_functions(self, functions: List[ast.FuncDecl]) -> None:
        for decl in functions:
            symbol = decl.symbol or decl.name
            if decl.external:
                result_type = self.c_function_return_type(decl)
                param_types = [
                    self.c_llvm_type(param.type_name) for param in decl.params
                ]
            else:
                result_type = self.function_return_type(decl)
                param_types = [
                    self.llvm_type(param.type_name) for param in decl.params
                ]
            function = ir.Function(
                self.module,
                ir.FunctionType(result_type, param_types),
                name=symbol,
            )
            if not decl.external:
                function.linkage = "internal"
            for index, param in enumerate(decl.params):
                function.args[index].name = param.name
            self.functions[symbol] = function
            self.function_decls[symbol] = decl

    def generate_function(self, decl: ast.FuncDecl) -> None:
        symbol = decl.symbol or decl.name
        function = self.functions[symbol]
        entry = function.append_basic_block("entry")
        self.builder = ir.IRBuilder(entry)
        self._reset_function_state()
        self.current_function = decl

        # Parameters are mutable locals, just like `var`.
        for param, argument in zip(decl.params, function.args):
            slot = self.builder.alloca(self.llvm_type(param.type_name), name=param.name)
            self.builder.store(argument, slot)
            self.scopes[-1][param.name] = slot

        for local in _collect_var_decls(decl.body.statements):
            self._allocate_decl(local)

        self.statement(decl.body)

        if not self.builder.block.is_terminated:
            if decl.return_types:
                # The checker rejects missing returns; this keeps the IR valid.
                self.builder.unreachable()
            else:
                self.builder.ret_void()

        self.current_function = None

    def _reset_function_state(self) -> None:
        self.slots = {}
        self.multi_slots = {}
        self.scopes = [{}]
        self.loop_stack = []

    def _allocate_decl(self, decl: Any) -> None:
        if isinstance(decl, ast.VarDecl):
            self.slots[id(decl)] = self.builder.alloca(
                self.llvm_type(decl.type), name=decl.name
            )
        else:
            self.multi_slots[id(decl)] = [
                self.builder.alloca(self.llvm_type(binding.type_name), name=binding.name)
                for binding in decl.bindings
            ]

    # -- statements --------------------------------------------------------
    def statement(self, node: Any) -> None:
        if self.builder.block.is_terminated:
            return  # dead code after return

        if isinstance(node, ast.FuncDecl):
            return  # emitted separately

        if isinstance(node, ast.VarDecl):
            slot = self.slots[id(node)]
            value = self.expr(node.init)
            value = self.coerce(value, node.init_type, node.type)
            self.builder.store(value, slot)
            self.scopes[-1][node.name] = slot

        elif isinstance(node, ast.VarDeclMulti):
            value = self.expr(node.init)
            slots = self.multi_slots[id(node)]
            for index, (binding, return_type) in enumerate(
                zip(node.bindings, node.init.return_types)
            ):
                item = self.builder.extract_value(value, index)
                item = self.coerce(item, return_type, binding.type_name)
                self.builder.store(item, slots[index])
                self.scopes[-1][binding.name] = slots[index]

        elif isinstance(node, ast.Assign):
            slot = self.lookup(node.name, node)
            value = self.expr(node.value)
            value = self.coerce(value, node.value_type, node.var_type)
            self.builder.store(value, slot)

        elif isinstance(node, ast.IndexAssign):
            array_value = self.expr(node.target)
            data_ptr = self.builder.extract_value(array_value, 1)
            element_type = node.target.type[:-2] if getattr(node.target, "type", "").endswith("[]") else node.target_type[:-2]
            typed_ptr = self.builder.bitcast(data_ptr, ir.PointerType(self.llvm_type(element_type)))
            index_value = self.expr(node.index)
            gep = self.builder.gep(typed_ptr, [index_value], inbounds=True)
            value = self.expr(node.value)
            value = self.coerce(value, node.value_type, element_type)
            self.builder.store(value, gep)

        elif isinstance(node, ast.ReturnStmt):
            self.emit_return(node)

        elif isinstance(node, ast.ExprStmt):
            self.expr(node.expr)

        elif isinstance(node, ast.PrintStmt):
            self.emit_print(node)

        elif isinstance(node, ast.Block):
            self.scopes.append({})
            for statement in node.statements:
                self.statement(statement)
            self.scopes.pop()

        elif isinstance(node, ast.IfStmt):
            self.emit_if(node)

        elif isinstance(node, ast.WhileStmt):
            self.emit_while(node)

        elif isinstance(node, ast.ForStmt):
            self.emit_for(node)

        elif isinstance(node, ast.BreakStmt):
            if not self.loop_stack:
                raise RuntimeError("'break' is only allowed inside a loop")
            self.builder.branch(self.loop_stack[-1][0])

        elif isinstance(node, ast.ContinueStmt):
            if not self.loop_stack:
                raise RuntimeError("'continue' is only allowed inside a loop")
            self.builder.branch(self.loop_stack[-1][1])

        else:  # pragma: no cover - defensive
            raise RuntimeError(f"unhandled statement {type(node).__name__}")

    def emit_return(self, node: ast.ReturnStmt) -> None:
        expected = self.current_function.return_types
        if not expected:
            self.builder.ret_void()
            return

        values = []
        for value_node, expected_type in zip(node.values, expected):
            value = self.expr(value_node)
            values.append(self.coerce(value, value_node.type, expected_type))

        if len(values) == 1:
            self.builder.ret(values[0])
            return

        struct_type = self.function_return_type(self.current_function)
        aggregate = ir.Constant(struct_type, ir.Undefined)
        for index, value in enumerate(values):
            aggregate = self.builder.insert_value(aggregate, value, index)
        self.builder.ret(aggregate)

    def emit_print(self, node: ast.PrintStmt) -> None:
        for index, argument in enumerate(node.args):
            value = self.expr(argument)
            type_name = argument.type
            if type_name.endswith("[]"):
                self.emit_print_array(value, type_name)
            elif type_name == "any":
                self.builder.call(self.print_any, [value])
            else:
                if type_name == "bool":
                    value = self.builder.zext(value, self.i32)
                self.builder.call(self.printers[type_name], [value])
            if index != len(node.args) - 1:
                self.builder.call(self.print_space, [])
        self.builder.call(self.print_nl, [])

    def emit_print_array(self, value: ir.Value, type_name: str) -> None:
        element_type = type_name[:-2]
        length = self.builder.extract_value(value, 0)
        data_ptr = self.builder.extract_value(value, 1)
        typed_ptr = self.builder.bitcast(
            data_ptr, ir.PointerType(self.llvm_type(element_type))
        )

        self.builder.call(self.printers["string"], [self.string_pointer("[")])

        function = self.builder.function
        index_slot = self.builder.alloca(self.i64, name="nova.arr.index")
        self.builder.store(ir.Constant(self.i64, 0), index_slot)

        condition_block = function.append_basic_block("nova.arr.cond")
        body_block = function.append_basic_block("nova.arr.body")
        end_block = function.append_basic_block("nova.arr.end")

        self.builder.branch(condition_block)
        self.builder.position_at_end(condition_block)
        current_index = self.builder.load(index_slot)
        has_more = self.builder.icmp_signed("<", current_index, length)
        self.builder.cbranch(has_more, body_block, end_block)

        self.builder.position_at_end(body_block)
        current_index = self.builder.load(index_slot)
        is_first = self.builder.icmp_signed("==", current_index, ir.Constant(self.i64, 0))
        not_first_block = function.append_basic_block("nova.arr.not_first")
        print_block = function.append_basic_block("nova.arr.print")
        self.builder.cbranch(is_first, print_block, not_first_block)

        self.builder.position_at_end(not_first_block)
        self.builder.call(self.printers["string"], [self.string_pointer(", ")])
        self.builder.branch(print_block)

        self.builder.position_at_end(print_block)
        element_ptr = self.builder.gep(typed_ptr, [current_index], inbounds=True)
        element = self.builder.load(element_ptr)
        if element_type == "bool":
            element = self.builder.zext(element, self.i32)
        self.builder.call(self.printers[element_type], [element])

        current_index = self.builder.load(index_slot)
        current_index = self.builder.add(current_index, ir.Constant(self.i64, 1))
        self.builder.store(current_index, index_slot)
        self.builder.branch(condition_block)

        self.builder.position_at_end(end_block)
        self.builder.call(self.printers["string"], [self.string_pointer("]")])

    def emit_if(self, node: ast.IfStmt) -> None:
        condition = self.expr(node.condition)
        function = self.builder.function
        then_block = function.append_basic_block("if.then")
        end_block = function.append_basic_block("if.end")
        else_block = function.append_basic_block("if.else") if node.else_branch else None

        self.builder.cbranch(condition, then_block, else_block or end_block)

        self.builder.position_at_end(then_block)
        self.statement(node.then_branch)
        if not self.builder.block.is_terminated:
            self.builder.branch(end_block)

        if else_block is not None:
            self.builder.position_at_end(else_block)
            self.statement(node.else_branch)
            if not self.builder.block.is_terminated:
                self.builder.branch(end_block)

        self.builder.position_at_end(end_block)

    def emit_while(self, node: ast.WhileStmt) -> None:
        function = self.builder.function
        condition_block = function.append_basic_block("while.cond")
        body_block = function.append_basic_block("while.body")
        end_block = function.append_basic_block("while.end")

        self.builder.branch(condition_block)

        self.builder.position_at_end(condition_block)
        condition = self.expr(node.condition)
        self.builder.cbranch(condition, body_block, end_block)

        self.builder.position_at_end(body_block)
        self.loop_stack.append((end_block, condition_block))
        self.statement(node.body)
        self.loop_stack.pop()
        if not self.builder.block.is_terminated:
            self.builder.branch(condition_block)

        self.builder.position_at_end(end_block)

    def emit_for(self, node: ast.ForStmt) -> None:
        function = self.builder.function

        if node.init is not None:
            self.statement(node.init)

        condition_block = function.append_basic_block("for.cond")
        body_block = function.append_basic_block("for.body")
        increment_block = function.append_basic_block("for.inc")
        end_block = function.append_basic_block("for.end")

        self.builder.branch(condition_block)

        self.builder.position_at_end(condition_block)
        if node.condition is not None:
            condition = self.expr(node.condition)
            self.builder.cbranch(condition, body_block, end_block)
        else:
            self.builder.branch(body_block)

        self.builder.position_at_end(body_block)
        self.loop_stack.append((end_block, increment_block))
        self.statement(node.body)
        self.loop_stack.pop()
        if not self.builder.block.is_terminated:
            self.builder.branch(increment_block)

        self.builder.position_at_end(increment_block)
        if node.increment is not None:
            self.statement(node.increment)
        if not self.builder.block.is_terminated:
            self.builder.branch(condition_block)

        self.builder.position_at_end(end_block)

    # -- expressions -------------------------------------------------------
    def expr(self, node: Any) -> ir.Value:
        if isinstance(node, ast.IntLit):
            return ir.Constant(self.i64, node.value)
        if isinstance(node, ast.FloatLit):
            return ir.Constant(self.f64, node.value)
        if isinstance(node, ast.StringLit):
            return self.string_pointer(node.value)
        if isinstance(node, ast.BoolLit):
            return ir.Constant(self.i1, node.value)
        if isinstance(node, ast.NilLit):
            return ir.Constant(self.ptr, None)
        if isinstance(node, ast.Var):
            return self.builder.load(self.lookup(node.name, node), name=node.name)
        if isinstance(node, ast.QualifiedVar):
            return self.builder.load(self.global_slots[node.symbol], name=node.name)
        if isinstance(node, ast.ArrayLit):
            return self.emit_array_literal(node)
        if isinstance(node, ast.Index):
            return self.emit_index(node)
        if isinstance(node, ast.TypeAssert):
            return self.emit_type_assert(node)
        if isinstance(node, ast.Call) and node.name == "len":
            argument = node.args[0]
            argument_type = node.arg_types[0]
            value = self.expr(argument)
            if argument_type.endswith("[]"):
                return self.builder.extract_value(value, 0)
            return self.builder.call(self.strlen, [value])
        if isinstance(node, ast.Call) and node.name == "type":
            argument = node.args[0]
            argument_type = node.arg_types[0]
            if argument_type == "any":
                value = self.expr(argument)
                return self.builder.call(self.type_name, [value])
            return self.string_pointer(argument_type)
        if isinstance(node, ast.Call) and node.name == "gc":
            self.builder.call(self.nova_gc, [])
            return ir.Constant(self.i64, 0)
        if isinstance(node, ast.Call) and node.module == "errors" and node.name == "New":
            return self.builder.call(self.error_new, [self.expr(node.args[0])])
        if isinstance(node, ast.Call) and node.name == "Message" and (node.module is not None or node.receiver is not None):
            receiver = (self.expr(node.receiver) if node.receiver is not None
                        else self.builder.load(self.lookup(node.module, node), name=node.module))
            return self.builder.call(self.error_message, [receiver])
        if isinstance(node, ast.Call):
            return self.emit_call(node)
        if isinstance(node, ast.Unary):
            return self.emit_unary(node)
        if isinstance(node, ast.Binary):
            return self.emit_binary(node)

        raise RuntimeError(f"unhandled expression {type(node).__name__}")  # pragma: no cover

    def emit_array_literal(self, node: ast.ArrayLit) -> ir.Value:
        array_type = node.type
        element_type = array_type[:-2]
        struct_type = self.llvm_type(array_type)
        count = len(node.elements)

        element_llvm = self.llvm_type(element_type)
        if count == 0:
            data_ptr = ir.Constant(ir.PointerType(element_llvm), None)
        else:
            element_size = 8
            if element_type == "bool":
                element_size = 1
            alloc_kind = 0
            if element_type == "string":
                alloc_kind = 1
            elif element_type == "any":
                alloc_kind = 2
            raw = self.builder.call(
                self.nova_alloc,
                [ir.Constant(self.i64, count * element_size), ir.Constant(self.i32, alloc_kind)],
            )
            typed_ptr = self.builder.bitcast(raw, ir.PointerType(element_llvm))
            data_ptr = typed_ptr
            for index, element in enumerate(node.elements):
                value = self.expr(element)
                value = self.coerce(value, element.type, element_type)
                gep = self.builder.gep(
                    typed_ptr, [ir.Constant(self.i64, index)], inbounds=True
                )
                self.builder.store(value, gep)

        aggregate = ir.Constant(struct_type, ir.Undefined)
        aggregate = self.builder.insert_value(
            aggregate, ir.Constant(self.i64, count), 0
        )
        aggregate = self.builder.insert_value(aggregate, data_ptr, 1)
        return aggregate

    def emit_index(self, node: ast.Index) -> ir.Value:
        array_value = self.expr(node.target)
        target_type = getattr(node.target, "type", "")
        if not target_type.endswith("[]"):
            raise RuntimeError("cannot index a non-array value")
        element_type = target_type[:-2]
        data_ptr = self.builder.extract_value(array_value, 1)
        typed_ptr = self.builder.bitcast(
            data_ptr, ir.PointerType(self.llvm_type(element_type))
        )
        index_value = self.expr(node.index)
        gep = self.builder.gep(typed_ptr, [index_value], inbounds=True)
        return self.builder.load(gep)

    def emit_type_assert(self, node: ast.TypeAssert) -> ir.Value:
        target_type = getattr(node.target, "type", "")
        if target_type == node.type_name:
            return self.expr(node.target)
        if target_type != "any":
            raise RuntimeError(f"cannot assert {target_type} to {node.type_name}")

        value = self.expr(node.target)
        if node.type_name == "int":
            return self.builder.call(self.any_to_int, [value])
        if node.type_name == "float":
            return self.builder.call(self.any_to_float, [value])
        if node.type_name == "bool":
            return self.builder.call(self.any_to_bool, [value])
        if node.type_name == "string":
            return self.builder.call(self.any_to_string, [value])
        raise RuntimeError(f"unsupported type assertion to {node.type_name}")

    def emit_call(self, node: ast.Call) -> ir.Value:
        symbol = node.symbol or node.name
        function = self.functions[symbol]
        declaration = self.function_decls[symbol]
        param_types = [param.type_name for param in declaration.params]
        is_variadic = bool(declaration.params and declaration.params[-1].variadic)
        pass_array = getattr(node, "variadic_array_arg", False)
        variadic = is_variadic and not pass_array

        arguments = []
        fixed_count = len(param_types)
        if variadic and param_types:
            fixed_count = len(param_types) - 1

        for index in range(min(fixed_count, len(node.args))):
            argument_node = node.args[index]
            actual_type = node.arg_types[index]
            expected_type = param_types[index]
            value = self.expr(argument_node)
            value = self.coerce(value, actual_type, expected_type)
            if declaration.external and expected_type == "bool":
                value = self.builder.zext(value, self.i32)
            arguments.append(value)

        if variadic and param_types:
            element_type = param_types[-1][:-2] if param_types[-1].endswith("[]") else param_types[-1]
            array_type = param_types[-1]
            values = []
            for index in range(fixed_count, len(node.args)):
                argument_node = node.args[index]
                actual_type = node.arg_types[index]
                value = self.expr(argument_node)
                value = self.coerce(value, actual_type, element_type)
                values.append(value)

            count = len(values)
            if count == 0:
                data_ptr = ir.Constant(ir.PointerType(self.llvm_type(element_type)), None)
            else:
                element_llvm = self.llvm_type(element_type)
                element_size = 8
                if element_type == "bool":
                    element_size = 1
                alloc_kind = 0
                if element_type == "string":
                    alloc_kind = 1
                elif element_type == "any":
                    alloc_kind = 2
                raw = self.builder.call(
                    self.nova_alloc,
                    [ir.Constant(self.i64, count * element_size), ir.Constant(self.i32, alloc_kind)],
                )
                typed_ptr = self.builder.bitcast(raw, ir.PointerType(element_llvm))
                data_ptr = typed_ptr
                for index, value in enumerate(values):
                    gep = self.builder.gep(
                        typed_ptr, [ir.Constant(self.i64, index)], inbounds=True
                    )
                    self.builder.store(value, gep)

            aggregate = ir.Constant(self.llvm_type(array_type), ir.Undefined)
            aggregate = self.builder.insert_value(
                aggregate, ir.Constant(self.i64, count), 0
            )
            aggregate = self.builder.insert_value(aggregate, data_ptr, 1)
            arguments.append(aggregate)

        result = self.builder.call(function, arguments)

        if getattr(declaration, "owned", False) and declaration.return_types == ["string"]:
            result = self.builder.call(self.own_string, [result])

        if declaration.external and declaration.return_types == ["bool"]:
            return self.builder.icmp_signed(
                "!=", result, ir.Constant(self.i32, 0)
            )
        return result

    def emit_unary(self, node: ast.Unary) -> ir.Value:
        value = self.expr(node.operand)
        if node.op == "-":
            if node.type == "float":
                return self.builder.fneg(value)
            return self.builder.call(self.int_neg, [value])
        return self.builder.not_(value)

    def emit_binary(self, node: ast.Binary) -> ir.Value:
        op = node.op

        if op in ("&&", "||"):
            return self.emit_logical(node)

        left = self.expr(node.left)
        right = self.expr(node.right)
        left_type = node.left.type
        right_type = node.right.type

        if op == "+" and left_type == "string":
            return self.builder.call(self.str_concat, [left, right])

        if op in ("==", "!=") and left_type == "string":
            equal = self.builder.call(self.str_eq, [left, right])
            is_equal = self.builder.icmp_signed(
                "!=", equal, ir.Constant(self.i32, 0)
            )
            return is_equal if op == "==" else self.builder.not_(is_equal)

        if op in ("+", "-", "*", "/", "%"):
            if left_type == "float" or right_type == "float":
                left = self.coerce(left, left_type, "float")
                right = self.coerce(right, right_type, "float")
                operations = {
                    "+": self.builder.fadd,
                    "-": self.builder.fsub,
                    "*": self.builder.fmul,
                    "/": self.builder.fdiv,
                    "%": self.builder.frem,
                }
                return operations[op](left, right)

            operations = {
                "+": self.int_add,
                "-": self.int_sub,
                "*": self.int_mul,
                "/": self.int_div,
                "%": self.int_mod,
            }
            return self.builder.call(operations[op], [left, right])

        if op in ("<", "<=", ">", ">=", "==", "!="):
            if left_type == "float" or right_type == "float":
                left = self.coerce(left, left_type, "float")
                right = self.coerce(right, right_type, "float")
                predicates = {
                    "<": "olt",
                    "<=": "ole",
                    ">": "ogt",
                    ">=": "oge",
                    "==": "oeq",
                    "!=": "one",
                }
                return self.builder.fcmp_ordered(predicates[op], left, right)

            if left_type == "bool":
                predicate = "==" if op == "==" else "!="
                return self.builder.icmp_signed(predicate, left, right)

            return self.builder.icmp_signed(op, left, right)

        raise RuntimeError(f"unhandled operator {op}")  # pragma: no cover

    def emit_logical(self, node: ast.Binary) -> ir.Value:
        """Short-circuit evaluation of && and ||."""
        left = self.expr(node.left)
        current = self.builder.block
        function = self.builder.function
        rhs_block = function.append_basic_block("logic.rhs")
        end_block = function.append_basic_block("logic.end")

        if node.op == "&&":
            self.builder.cbranch(left, rhs_block, end_block)
        else:
            self.builder.cbranch(left, end_block, rhs_block)

        self.builder.position_at_end(rhs_block)
        right = self.expr(node.right)
        rhs_end = self.builder.block
        self.builder.branch(end_block)

        self.builder.position_at_end(end_block)
        phi = self.builder.phi(self.i1)
        short_circuit = ir.Constant(self.i1, node.op == "||")
        phi.add_incoming(short_circuit, current)
        phi.add_incoming(right, rhs_end)
        return phi

    # -- helpers -----------------------------------------------------------
    def llvm_type(self, type_name: str) -> ir.Type:
        if type_name.endswith("[]"):
            base = type_name[:-2]
            return ir.LiteralStructType(
                [self.i64, ir.PointerType(self.llvm_type(base))]
            )
        if type_name == "any":
            # Represent ``any`` as a pointer to a heap-allocated tagged value.
            # Passing structs by value across the C ABI is fragile, so a pointer
            # is used instead.
            return self.ptr
        return {
            "int": self.i64,
            "float": self.f64,
            "bool": self.i1,
            "string": self.ptr,
            "error": self.ptr,
        }[type_name]

    def function_return_type(self, decl: ast.FuncDecl) -> ir.Type:
        types = decl.return_types
        if not types:
            return self.void
        if len(types) == 1:
            return self.llvm_type(types[0])
        return ir.LiteralStructType([self.llvm_type(type_name) for type_name in types])

    def c_llvm_type(self, type_name: str) -> ir.Type:
        """LLVM type used at the C ABI boundary.

        Nova ``bool`` is an i1 internally but a C ``int`` externally.  The
        other supported types already have a natural C representation.
        """
        if type_name == "bool":
            return self.i32
        return self.llvm_type(type_name)

    def c_function_return_type(self, decl: ast.FuncDecl) -> ir.Type:
        if not decl.return_types:
            return self.void
        return self.c_llvm_type(decl.return_types[0])

    def coerce(self, value: ir.Value, from_type: str, to_type: str) -> ir.Value:
        if from_type == to_type:
            return value
        if from_type == "int" and to_type == "float":
            return self.builder.sitofp(value, self.f64)
        if from_type == "nil" and to_type == "error":
            return value
        if to_type == "any":
            struct_type = ir.LiteralStructType([self.i32, self.i64, self.f64, self.ptr])
            raw = self.builder.call(self.nova_alloc, [ir.Constant(self.i64, 32), ir.Constant(self.i32, 3)])
            ptr = self.builder.bitcast(raw, ir.PointerType(struct_type))
            if from_type == "int":
                self.builder.store(ir.Constant(self.i32, 0), self.builder.gep(ptr, [ir.Constant(self.i32, 0), ir.Constant(self.i32, 0)], inbounds=True))
                self.builder.store(value, self.builder.gep(ptr, [ir.Constant(self.i32, 0), ir.Constant(self.i32, 1)], inbounds=True))
                return self.builder.bitcast(ptr, self.ptr)
            if from_type == "float":
                self.builder.store(ir.Constant(self.i32, 1), self.builder.gep(ptr, [ir.Constant(self.i32, 0), ir.Constant(self.i32, 0)], inbounds=True))
                self.builder.store(value, self.builder.gep(ptr, [ir.Constant(self.i32, 0), ir.Constant(self.i32, 2)], inbounds=True))
                return self.builder.bitcast(ptr, self.ptr)
            if from_type == "bool":
                value = self.builder.zext(value, self.i64)
                self.builder.store(ir.Constant(self.i32, 2), self.builder.gep(ptr, [ir.Constant(self.i32, 0), ir.Constant(self.i32, 0)], inbounds=True))
                self.builder.store(value, self.builder.gep(ptr, [ir.Constant(self.i32, 0), ir.Constant(self.i32, 1)], inbounds=True))
                return self.builder.bitcast(ptr, self.ptr)
            if from_type == "string":
                zero = ir.Constant(self.i64, 0)
                self.builder.store(ir.Constant(self.i32, 3), self.builder.gep(ptr, [ir.Constant(self.i32, 0), ir.Constant(self.i32, 0)], inbounds=True))
                self.builder.store(zero, self.builder.gep(ptr, [ir.Constant(self.i32, 0), ir.Constant(self.i32, 1)], inbounds=True))
                self.builder.store(ir.Constant(self.f64, 0.0), self.builder.gep(ptr, [ir.Constant(self.i32, 0), ir.Constant(self.i32, 2)], inbounds=True))
                self.builder.store(value, self.builder.gep(ptr, [ir.Constant(self.i32, 0), ir.Constant(self.i32, 3)], inbounds=True))
                return self.builder.bitcast(ptr, self.ptr)
        raise RuntimeError(f"cannot coerce {from_type} to {to_type}")  # pragma: no cover

    def lookup(self, name: str, node: ast.Node) -> ir.AllocaInstr:
        for scope in reversed(self.scopes):
            if name in scope:
                return scope[name]
        symbol = getattr(node, "symbol", "")
        if symbol and symbol in self.global_slots:
            return self.global_slots[symbol]
        raise RuntimeError(f"unknown variable {name} at {node.line}:{node.col}")  # pragma: no cover

    def string_pointer(self, text: str) -> ir.Value:
        global_var = self.string_globals.get(text)
        if global_var is None:
            data = text.encode("utf-8") + b"\x00"
            array_type = ir.ArrayType(self.i8, len(data))
            global_var = ir.GlobalVariable(
                self.module, array_type, name=f"nova.str.{len(self.string_globals)}"
            )
            global_var.linkage = "internal"
            global_var.global_constant = True
            global_var.unnamed_addr = True
            global_var.initializer = ir.Constant(array_type, bytearray(data))
            self.string_globals[text] = global_var

        zero = ir.Constant(self.i32, 0)
        return self.builder.gep(global_var, [zero, zero])


def generate_ir(program: ast.Program, module_name: str = "nova",
                triple: str | None = None) -> str:
    return CodeGenerator(module_name, triple).generate(program)
