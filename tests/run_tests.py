"""End-to-end tests for the Nova compiler.

Each positive case is compiled to a real executable with LLVM and executed;
its stdout is compared with the expected output.  Negative cases must produce
a compiler diagnostic containing a given message.

Run with:  python tests/run_tests.py
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from nova.cli import _compile_to  # noqa: E402
from nova.diagnostics import NovaError  # noqa: E402


def _brace_delta(line: str) -> int:
    delta = 0
    in_string = False
    escaped = False
    index = 0
    while index < len(line):
        char = line[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        else:
            if char == '"':
                in_string = True
            elif char == "/" and index + 1 < len(line) and line[index + 1] == "/":
                break
            elif char == "{":
                delta += 1
            elif char == "}":
                delta -= 1
        index += 1
    return delta


def assemble(source: str) -> str:
    """Turn an old-style test snippet into a complete Nova file.

    Snippets which already start with ``package`` are used verbatim.  Other
    snippets may contain top-level functions followed by statements; the
    functions stay at the top level and the statements go into ``main``.
    """
    source = source.strip()
    if source.startswith("package "):
        return source + "\n"

    lines = source.splitlines()
    functions = []
    body = []
    index = 0
    while index < len(lines):
        stripped = lines[index].lstrip()
        if stripped.startswith("func ") or stripped.startswith("public func "):
            block = [lines[index]]
            depth = _brace_delta(lines[index])
            index += 1
            while index < len(lines) and depth > 0:
                block.append(lines[index])
                depth += _brace_delta(lines[index])
                index += 1
            functions.append("\n".join(block))
        else:
            body.append(lines[index])
            index += 1

    parts = ["package main", ""]
    if functions:
        parts.append("\n\n".join(functions))
        parts.append("")
    parts.append("func main() -> void {")
    parts.extend(body)
    parts.append("}")
    return "\n".join(parts) + "\n"

POSITIVE = [
    (
        "hello",
        'print("hello, world")',
        "hello, world\n",
    ),
    (
        "int_arithmetic",
        """
var a: int = 2 + 3 * 4
var b: int = (2 + 3) * 4
var c: int = 17 / 5
var d: int = 17 % 5
print(a, b, c, d)
""",
        "14 20 3 2\n",
    ),
    (
        "int_arithmetic_boundaries",
        """
var maximum: int = 9223372036854775807
var minimum: int = -9223372036854775808
print(maximum, minimum)
print(minimum % -1)
""",
        "9223372036854775807 -9223372036854775808\n0\n",
    ),
    (
        "negative_numbers",
        """
var x: int = -5
var y: float = -2.5
print(x + 2, y * 2)
""",
        "-3 -5.0\n",
    ),
    (
        "floats",
        """
var x: float = 1.5 * 2
print(x)
print(1.0 / 4.0)
print(1 + 0.5)
""",
        "3.0\n0.25\n1.5\n",
    ),
    (
        "booleans",
        """
print(true, false)
print(!true, not false)
print(true && false, true || false)
""",
        "true false\nfalse true\nfalse true\n",
    ),
    (
        "comparisons",
        """
print(1 < 2, 2 <= 2, 3 > 4)
print(5 == 5, 5 != 5, 1.5 >= 1.5)
print(2 == 2.0)
""",
        "true true false\ntrue false true\ntrue\n",
    ),
    (
        "strings",
        """
var s: string = "no" + "va"
print(s, s == "nova", s != "x")
print("a" + "b" + "c")
""",
        "nova true true\nabc\n",
    ),
    (
        "unicode_strings",
        'print("Документы — файл")',
        "Документы — файл\n",
    ),
    (
        "string_backslash_escape",
        r'''
var path: string = "C:\\Nova\\bin"
print(path)
''',
        "C:\\Nova\\bin\n",
    ),
    (
        "raw_strings",
        r'''
var path: string = ``C:\Nova\bin``
var text: string = ``first line
second "line"``
print(path)
print(text)
''',
        "C:\\Nova\\bin\nfirst line\nsecond \"line\"\n",
    ),
    (
        "errors",
        '''
func validate(ok: bool) -> error {
    if (ok) {
        return errors.New("validation failed")
    }
    return errors.New("not valid")
}

var first: error = errors.New("missing file")
var second: error = errors.New("missing file")
var result: error = validate(true)
print(first.Message(), result.Message(), first == second)
print(first != nil, nil == errors.New("another error"))
''',
        "missing file validation failed false\ntrue false\n",
    ),
    (
        "assignment",
        """
var x: int = 1
x = x + 41
print(x)
var f: float = 1
f = 2
print(f)
""",
        "42\n2.0\n",
    ),
    (
        "if_else",
        """
var x: int = 7
if (x > 10) {
    print("big")
} else if (x > 5) {
    print("medium")
} else {
    print("small")
}
""",
        "medium\n",
    ),
    (
        "while",
        """
var i: int = 1
var sum: int = 0
while (i <= 10) {
    sum = sum + i
    i = i + 1
}
print(sum)
""",
        "55\n",
    ),
    (
        "scopes",
        """
var x: int = 1
if (true) {
    var x: int = 2
    print(x)
}
print(x)
""",
        "2\n1\n",
    ),
    (
        "logical_precedence",
        """
print(true || false && false)
print((true || false) && false)
""",
        "true\nfalse\n",
    ),
    (
        "empty_print",
        "print()",
        "\n",
    ),
    (
        "loop_and_strings",
        """
var i: int = 0
var text: string = ""
while (i < 3) {
    text = text + "x"
    i = i + 1
}
print(text)
""",
        "xxx\n",
    ),
    (
        "nested_loops_primes",
        """
var n: int = 2
while (n <= 30) {
    var is_prime: bool = true
    var d: int = 2
    while (d * d <= n && is_prime) {
        if (n % d == 0) {
            is_prime = false
        }
        d = d + 1
    }
    if (is_prime && n > 1) {
        print(n)
    }
    n = n + 1
}
""",
        "2\n3\n5\n7\n11\n13\n17\n19\n23\n29\n",
    ),
    (
        "while_break_continue",
        """
var i: int = 0
var sum: int = 0
while (i < 10) {
    i = i + 1
    if (i % 2 == 0) {
        continue
    }
    if (i > 7) {
        break
    }
    sum = sum + i
}
print(sum)
""",
        "16\n",
    ),
    (
        "for_break_continue",
        """
var sum: int = 0
for (var i: int = 0; i < 10; i = i + 1) {
    if (i == 2) {
        continue
    }
    if (i == 6) {
        break
    }
    sum = sum + i
}
print(sum)
""",
        "13\n",
    ),
    (
        "nested_break_continue",
        """
var total: int = 0
for (var i: int = 0; i < 3; i = i + 1) {
    for (var j: int = 0; j < 5; j = j + 1) {
        if (j == 2) {
            break
        }
        if (i == 1) {
            continue
        }
        total = total + 1
    }
}
print(total)
""",
        "4\n",
    ),
    (
        "short_circuit",
        """
var zero: int = 0
var safe: bool = (zero != 0) && (10 / zero > 1)
print(safe)
print(true || (10 / zero > 1))
""",
        "false\ntrue\n",
    ),
    (
        "functions_simple",
        """
func add(a: int, b: int) -> int {
    return a + b
}
func twice(x: int) -> int {
    return x * 2
}
print(add(2, 3), twice(4))
""",
        "5 8\n",
    ),
    (
        "functions_void_and_params",
        """
func greet(name: string) -> void {
    print("Hi,", name)
}
func bump(n: int) -> int {
    n = n + 1
    return n
}
greet("Nova")
print(bump(41))
""",
        "Hi, Nova\n42\n",
    ),
    (
        "functions_recursion",
        """
func fact(n: int) -> int {
    if (n <= 1) { return 1 }
    return n * fact(n - 1)
}
print(fact(10))
""",
        "3628800\n",
    ),
    (
        "functions_mutual_recursion",
        """
func is_even(n: int) -> bool {
    if (n == 0) { return true }
    return is_odd(n - 1)
}
func is_odd(n: int) -> bool {
    if (n == 0) { return false }
    return is_even(n - 1)
}
print(is_even(10), is_odd(7))
""",
        "true true\n",
    ),
    (
        "functions_multiple_returns",
        """
func divmod(a: int, b: int) -> int, int {
    return a / b, a % b
}
var quotient: int, remainder: int = divmod(17, 5)
print(quotient, remainder)
""",
        "3 2\n",
    ),
    (
        "functions_mixed_returns",
        """
func info(ok: bool, n: int) -> string, float {
    if (ok) { return "yes", n }
    return "no", n + 0.5
}
var label: string, value: float = info(true, 3)
print(label, value)
var label2: string, value2: float = info(false, 3)
print(label2, value2)
""",
        "yes 3.0\nno 3.5\n",
    ),
    (
        "functions_early_return",
        """
func sign(x: int) -> int {
    if (x > 0) { return 1 }
    if (x < 0) { return -1 }
    return 0
}
print(sign(5), sign(-5), sign(0))
""",
        "1 -1 0\n",
    ),
    (
        "functions_float_widening",
        """
func scale(x: float) -> float {
    return x * 2
}
print(scale(3))
""",
        "6.0\n",
    ),
    (
        "functions_dead_code_after_return",
        """
func f() -> int {
    return 1
    print("unreachable")
}
print(f())
""",
        "1\n",
    ),
    (
        "functions_multi_local",
        """
func divmod(a: int, b: int) -> int, int {
    return a / b, a % b
}
func sum_parts(a: int) -> int {
    var q: int, r: int = divmod(a, 3)
    return q + r
}
print(sum_parts(17))
""",
        "7\n",
    ),
    (
        "functions_in_conditions",
        """
func positive(n: int) -> bool {
    return n > 0
}
var i: int = 0
var count: int = 0
while (positive(3) && i < 5) {
    count = count + 1
    i = i + 1
}
print(count, positive(-1))
""",
        "5 false\n",
    ),
    (
        "functions_void_return",
        """
func stop() -> void {
    return
}
stop()
print("done")
""",
        "done\n",
    ),
    (
        "functions_else_if_paths",
        """
func grade(n: int) -> string {
    if (n >= 90) {
        return "A"
    } else if (n >= 80) {
        return "B"
    } else {
        return "C"
    }
}
print(grade(95), grade(85), grade(70))
""",
        "A B C\n",
    ),
    (
        "functions_return_widening",
        """
func half(n: int) -> float {
    return n / 2
}
print(half(5))
""",
        "2.0\n",
    ),
    (
        "arrays_basic",
        """
var xs: int[] = [1, 2, 3]
print(xs)
print(xs[0], xs[2])
xs[1] = 10
print(xs)
var ys: float[] = [1, 2.5]
print(ys)
var bs: bool[] = [true, false]
print(bs)
var ss: string[] = ["a", "b"]
print(ss)
print(len(ss), len("abc"), len(xs))
""",
        "[1, 2, 3]\n1 3\n[1, 10, 3]\n[1.0, 2.5]\n[true, false]\n[a, b]\n2 3 3\n",
    ),
]

NEGATIVE = [
    ("bad_initializer", 'var x: int = "hi"', "type mismatch"),
    ("redeclaration", "var x: int = 1\nvar x: int = 2", "already declared"),
    ("undefined", "print(y)", "undefined variable"),
    ("bad_condition", "if (1) { print(1) }", "must be bool"),
    ("break_outside_loop", "break", "'break' is only allowed inside a loop"),
    ("continue_outside_loop", "continue", "'continue' is only allowed inside a loop"),
    (
        "int_literal_overflow",
        "var x: int = 9223372036854775808",
        "does not fit into a 64-bit int",
    ),
    ("bool_from_int", "var b: bool = 1", "type mismatch"),
    ("bad_operands", "var x: int = 1 + true", "not defined for int and bool"),
    ("bad_assignment_target", "1 = 2", "invalid assignment target"),
    ("missing_annotation", "var x = 1", "expected ':'"),
    ("unterminated_string", 'print("abc)', "unterminated string"),
    ("unterminated_raw_string", "print(``abc)", "unterminated raw string"),
    (
        "error_string_comparison",
        'var err: error = errors.New("failed")\nprint(err == "failed")',
        "cannot compare error with string",
    ),
    (
        "error_message_receiver",
        'var text: string = "failed"\nprint(text.Message())',
        "only defined for error",
    ),
    (
        "nil_only_for_error",
        "var number: int = nil",
        "type mismatch",
    ),
    ("bad_assignment_type", 'var s: string = "a"\ns = 1', "cannot assign"),
    ("print_unknown", "print(zzz)", "undefined variable"),
    ("undefined_function", "print(nope(1))", "undefined function"),
    (
        "function_without_call",
        "func mult(a: int, b: int) -> int { return a * b }\nvar result: int = mult",
        "is not a value",
    ),
    (
        "wrong_argument_count",
        "func f(a: int) -> int { return a }\nprint(f())",
        "expects 1 argument",
    ),
    (
        "wrong_argument_type",
        'func f(a: int) -> int { return a }\nprint(f("x"))',
        "argument 1",
    ),
    (
        "top_level_statement",
        "package main\n\nreturn 1",
        "top level",
    ),
    (
        "capitalized_return",
        "func f() -> int { Return 1 }",
        "lowercase",
    ),
    (
        "missing_return_path",
        "func f(x: int) -> int { if (x > 0) { return 1 } }",
        "may not return",
    ),
    (
        "multi_return_in_expression",
        "func pair() -> int, int { return 1, 2 }\nprint(pair())",
        "returns 2 values",
    ),
    (
        "void_in_expression",
        "func f() -> void { return }\nvar x: int = f()",
        "does not return a value",
    ),
    (
        "duplicate_function",
        "func f() -> int { return 1 }\nfunc f() -> int { return 2 }",
        "already defined",
    ),
    (
        "main_must_return_void",
        "package main\n\nfunc main() -> int { return 0 }",
        "return void",
    ),
    (
        "nested_function",
        "func f() -> int {\n    func g() -> int { return 1 }\n    return 0\n}",
        "top level",
    ),
    (
        "multi_binding_count",
        "func pair() -> int, int { return 1, 2 }\nvar a: int, b: int, c: int = pair()",
        "binds 3",
    ),
    (
        "duplicate_parameter",
        "func f(a: int, a: int) -> int { return a }",
        "duplicate parameter",
    ),
    (
        "void_return_value",
        "func f() -> void { return 1 }",
        "returns 0 value",
    ),
    (
        "reserved_runtime_name",
        "func nova_helper() -> int { return 1 }",
        "reserved",
    ),
]


RAW_NEGATIVE = [
    (
        "package_required",
        "func main() -> void {\n}\n",
        "must start with",
    ),
    (
        "extern_body",
        "package main\n\n"
        "extern func c_add(a: int, b: int) -> int {\n"
        "    return a + b\n"
        "}\n\n"
        "func main() -> void {\n"
        "}\n",
        "extern functions cannot have a body",
    ),
    (
        "extern_owned_non_extern",
        "package main\n\n"
        "func stolen() -> owned string {\n"
        '    return "x"\n'
        "}\n\n"
        "func main() -> void {\n"
        "}\n",
        "'owned' is only allowed on extern functions",
    ),
    (
        "extern_owned_wrong_type",
        "package main\n\n"
        "extern func c_value() -> owned int\n\n"
        "func main() -> void {\n"
        "}\n",
        "'owned' requires a single string return type",
    ),
    (
        "extern_multiple_returns",
        "package main\n\n"
        "extern func c_pair() -> int, int\n\n"
        "func main() -> void {\n"
        "}\n",
        "cannot return multiple values",
    ),
    (
        "extern_main",
        "package main\n\n"
        "extern func main() -> void\n",
        "declared as extern",
    ),
    (
        "extern_invalid_c_name",
        "package main\n\n"
        'extern func f() -> int as "not-a-name"\n\n'
        "func main() -> void {\n"
        "}\n",
        "invalid C function name",
    ),
    (
        "extern_empty_c_name",
        "package main\n\n"
        'extern func f() -> int as ""\n\n'
        "func main() -> void {\n"
        "}\n",
        "must not be empty",
    ),
    (
        "extern_duplicate_c_symbol",
        "package main\n\n"
        'extern func a() -> int as "same"\n'
        'extern func b() -> int as "same"\n\n'
        "func main() -> void {\n"
        "}\n",
        "declared more than once",
    ),
    (
        "extern_reserved_c_name",
        "package main\n\n"
        'extern func f() -> int as "nova_x"\n\n'
        "func main() -> void {\n"
        "}\n",
        "reserved",
    ),
    (
        "import_after_function",
        'package main\n\nfunc main() -> void {\n}\n\nimport "x"\n',
        "imports must appear before",
    ),
    (
        "multiple_package_declarations",
        "package main\n\npackage main\n\nfunc main() -> void {\n}\n",
        "only one package",
    ),
    (
        "array_mixed_types",
        "package main\n\nfunc main() -> void {\n    var xs: int[] = [1, \"a\"]\n}\n",
        "type mismatch",
    ),
    (
        "array_bad_index",
        "package main\n\nfunc main() -> void {\n    var xs: int[] = [1, 2]\n    print(xs[true])\n}\n",
        "array index must be int",
    ),
    (
        "array_bad_assignment",
        "package main\n\nfunc main() -> void {\n    var xs: int[] = [1, 2]\n    xs[0] = \"a\"\n}\n",
        "type mismatch",
    ),
    (
        "any_array_argument",
        """package main

func accept(value: any) -> void {
    print(value)
}

func main() -> void {
    var values: any[] = ["a", 1]
    accept(values)
}
""",
        "has type any[], expected any",
    ),
]

PROJECT_POSITIVE = [
    (
        "project_imports_public_error_variable",
        "test/public-error-variable",
        {
            "src/main.nv": '''
package main

import "com.test/fs"

func main() -> void {
    print(fs.ErrNotPermission.Message())
    print(fs.Get().Message())
}
''',
            "libs/com.test/fs/fs.nv": '''
package fs

public var ErrNotPermission: error = errors.New("permission denied")

public func Get() -> error {
    return ErrNotPermission
}
''',
        },
        "permission denied\npermission denied\n",
    ),
    (
        "project_imports_public",
        "test/imports",
        {
            "src/main.nv": """
package main

import { "com.test/math" }

func main() -> void {
    print(math.Add(2, 3))
}
""",
            "libs/com.test/math/math.nv": """
package math

public func Add(a: int, b: int) -> int {
    return a + b
}
""",
        },
        "5\n",
    ),
    (
        "project_default_alias_is_package_name",
        "test/alias",
        {
            "src/main.nv": """
package main

import "com.test/lib1/v1"

func main() -> void {
    lv1.Hello()
}
""",
            "libs/com.test/lib1/v1/main.nv": """
package lv1

public func Hello() -> void {
    print("Hi")
}
""",
        },
        "Hi\n",
    ),
    (
        "project_explicit_alias",
        "test/two-utils",
        {
            "src/main.nv": """
package main

import {
    "com.test/a" as one
}
import "com.test/b" as two

func main() -> void {
    print(one.Value(), two.Value())
}
""",
            "libs/com.test/a/a.nv": """
package util

public func Value() -> int {
    return 1
}
""",
            "libs/com.test/b/b.nv": """
package util

public func Value() -> int {
    return 2
}
""",
        },
        "1 2\n",
    ),
    (
        "project_private_across_files",
        "test/private-files",
        {
            "src/main.nv": """
package main

import { "com.test/util" }

func main() -> void {
    print(util.Value())
}
""",
            "libs/com.test/util/value.nv": """
package util

public func Value() -> int {
    return helper()
}
""",
            "libs/com.test/util/helper.nv": """
package util

func helper() -> int {
    return 42
}
""",
        },
        "42\n",
    ),
    (
        "project_multi_file_main",
        "test/main-files",
        {
            "src/main.nv": """
package main

func main() -> void {
    print(helper())
}
""",
            "src/helper.nv": """
package main

func helper() -> int {
    return 7
}
""",
        },
        "7\n",
    ),
    (
        "project_multireturn_cross_package",
        "test/multi",
        {
            "src/main.nv": """
package main

import { "com.test/pair" }

func main() -> void {
    var a: int, b: int = pair.Split()
    print(a, b)
}
""",
            "libs/com.test/pair/pair.nv": """
package pair

public func Split() -> int, int {
    return 3, 4
}
""",
        },
        "3 4\n",
    ),
    (
        "project_imports_are_file_scoped",
        "test/file-imports",
        {
            "src/main.nv": """
package main

import "com.test/lib"

func main() -> void {
    print(helper())
}
""",
            "src/helper.nv": """
package main

import "com.test/lib"

func helper() -> int {
    return lib.Value()
}
""",
            "libs/com.test/lib/lib.nv": """
package lib

public func Value() -> int {
    return 5
}
""",
        },
        "5\n",
    ),
    (
        "project_ffi_c",
        "test/ffi",
        {
            "src/main.nv": """
package main

extern func c_add(a: int, b: int) -> int
extern func c_scale(x: float, n: int) -> float
extern func c_is_even(x: int) -> bool
extern func c_not(b: bool) -> bool
extern func c_label() -> string
extern func c_echo(s: string) -> void

func main() -> void {
    print(c_add(2, 3))
    print(c_scale(1.5, 2))
    print(c_is_even(4))
    print(c_not(false))
    print(c_label())
    c_echo("hi")
}
""",
            "c/ffi.c": """
#include <stdint.h>
#include <stdio.h>

int64_t c_add(int64_t a, int64_t b) { return a + b; }
double c_scale(double x, int64_t n) { return x * (double)n; }
int c_is_even(int64_t x) { return x % 2 == 0; }
int c_not(int b) { return !b; }
const char *c_label(void) { return "from-c"; }
void c_echo(const char *s) { printf("C:%s\\n", s); }
""",
        },
        "5\n3.0\ntrue\ntrue\nfrom-c\nC:hi\n",
    ),
    (
        "project_ffi_alias_and_public",
        "test/ffi-alias",
        {
            "src/main.nv": """
package main

import "test/ffi-alias/ffi"

func main() -> void {
    print(ffi.doubled(21))
}
""",
            "src/ffi/ffi.nv": """
package ffi

public extern func doubled(x: int) -> int as "real_name"
""",
            "c/alias.c": """
#include <stdint.h>

int64_t real_name(int64_t x) { return x * 2; }
""",
        },
        "42\n",
    ),
    (
        "project_internal_src_package",
        "test/module/v1",
        {
            "src/main.nv": """
package main

import "test/module/v1/plas"

func main() -> void {
    print(plas.Add(2, 3))
}
""",
            "src/plas/plas.nv": """
package plas

public func Add(a: int, b: int) -> int {
    return a + b
}
""",
        },
        "5\n",
    ),
    (
        "project_internal_package_chain",
        "test/chain-src",
        {
            "src/main.nv": """
package main

import "test/chain-src/wrap"

func main() -> void {
    print(wrap.Wrap())
}
""",
            "src/base/base.nv": """
package base

public func Base() -> int {
    return 10
}
""",
            "src/wrap/wrap.nv": """
package wrap

import "test/chain-src/base"

public func Wrap() -> int {
    return base.Base() + 1
}
""",
        },
        "11\n",
    ),
    (
        "project_transitive_import",
        "test/chain",
        {
            "src/main.nv": """
package main

import "com.test/wrap"

func main() -> void {
    print(wrap.Wrap())
}
""",
            "libs/com.test/base/base.nv": """
package base

public func Base() -> int {
    return 10
}
""",
            "libs/com.test/wrap/wrap.nv": """
package wrap

import "com.test/base"

public func Wrap() -> int {
    return base.Base() + 1
}
""",
        },
        "11\n",
    ),
]

STANDALONE_FFI = [
    (
        "standalone_c_source_and_link_arg",
        """
package main

extern func c_sqrt(x: float) -> float

func main() -> void {
    print(c_sqrt(9.0))
}
""",
        """
#include <math.h>

double c_sqrt(double x) {
    return sqrt(x);
}
""",
        "3.0\n",
    ),
    (
        "standalone_ffi_owned_string",
        """
package main

extern func c_greeting() -> owned string

func main() -> void {
    var text: string = c_greeting()
    print(text)
    gc()
    print("done")
}
""",
        """
#include <stdlib.h>
#include <string.h>

const char *c_greeting(void) {
    char *text = (char *)malloc(6);
    if (text == NULL) {
        return NULL;
    }
    memcpy(text, "hello", 6);
    return text;
}
""",
        "hello\ndone\n",
    ),
]


RUNTIME_FAILURES = [
    (
        "runtime_int_add_overflow",
        """
var x: int = 9223372036854775807
print(x + 1)
""",
        "integer overflow in addition",
    ),
    (
        "runtime_int_sub_overflow",
        """
var x: int = -9223372036854775807 - 1
print(x - 1)
""",
        "integer overflow in subtraction",
    ),
    (
        "runtime_int_mul_overflow",
        """
var x: int = 9223372036854775807
print(x * 2)
""",
        "integer overflow in multiplication",
    ),
    (
        "runtime_int_neg_overflow",
        """
var x: int = -9223372036854775807 - 1
print(-x)
""",
        "integer overflow in negation",
    ),
    (
        "runtime_int_div_zero",
        """
print(1 / 0)
""",
        "division by zero",
    ),
    (
        "runtime_int_mod_zero",
        """
print(1 % 0)
""",
        "modulo by zero",
    ),
    (
        "runtime_int_div_overflow",
        """
var x: int = -9223372036854775807 - 1
print(x / -1)
""",
        "integer overflow in division",
    ),
]


PROJECT_NEGATIVE = [
    (
        "project_root_import_forbidden",
        "test/root-import",
        {
            "src/main.nv": """
package main

import "test/root-import"

func main() -> void {
}
""",
        },
        "cannot import the project root",
    ),
    (
        "project_internal_package_missing",
        "test/internal-missing",
        {
            "src/main.nv": """
package main

import "test/internal-missing/nope"

func main() -> void {
}
""",
        },
        "not found",
    ),
    (
        "project_internal_package_named_main",
        "test/internal-main",
        {
            "src/main.nv": """
package main

import "test/internal-main/lib"

func main() -> void {
}
""",
            "src/lib/lib.nv": """
package main

public func Value() -> int {
    return 1
}
""",
        },
        "cannot be named 'main'",
    ),
    (
        "project_prefix_requires_boundary",
        "test/app",
        {
            "src/main.nv": """
package main

import "test/application/x"

func main() -> void {
}
""",
        },
        "not found",
    ),
    (
        "project_imports_not_shared_between_files",
        "test/import-scope",
        {
            "src/main.nv": """
package main

import "com.test/lib"

func main() -> void {
    print(helper())
}
""",
            "src/helper.nv": """
package main

func helper() -> int {
    return lib.Value()
}
""",
            "libs/com.test/lib/lib.nv": """
package lib

public func Value() -> int {
    return 5
}
""",
        },
        "unknown package alias",
    ),
    (
        "project_private_cross_package",
        "test/private-error",
        {
            "src/main.nv": """
package main

import { "com.test/util" }

func main() -> void {
    print(util.hidden())
}
""",
            "libs/com.test/util/util.nv": """
package util

func hidden() -> int {
    return 1
}
""",
        },
        "private",
    ),
    (
        "project_import_cycle",
        "test/cycle",
        {
            "src/main.nv": """
package main

import { "com.test/a" }

func main() -> void {
    print(a.A())
}
""",
            "libs/com.test/a/a.nv": """
package a

import { "com.test/b" }

public func A() -> int {
    return b.B()
}
""",
            "libs/com.test/b/b.nv": """
package b

import { "com.test/a" }

public func B() -> int {
    return a.A()
}
""",
        },
        "import cycle",
    ),
    (
        "project_package_mismatch",
        "test/mismatch",
        {
            "src/main.nv": """
package main

import { "com.test/mix" }

func main() -> void {
    print(one.Value())
}
""",
            "libs/com.test/mix/a.nv": """
package one

public func Value() -> int {
    return 1
}
""",
            "libs/com.test/mix/b.nv": """
package two

public func Other() -> int {
    return 2
}
""",
        },
        "different package names",
    ),
    (
        "project_missing_main",
        "test/no-main",
        {
            "src/main.nv": """
package main

func f() -> int {
    return 1
}
""",
        },
        "must define",
    ),
    (
        "project_public_main",
        "test/public-main",
        {
            "src/main.nv": """
package main

public func main() -> void {
}
""",
        },
        "must not be public",
    ),
    (
        "project_missing_import",
        "test/missing-import",
        {
            "src/main.nv": """
package main

import { "com.test/missing" }

func main() -> void {
}
""",
        },
        "not found",
    ),
    (
        "project_duplicate_function",
        "test/duplicate",
        {
            "src/main.nv": """
package main

import { "com.test/dup" }

func main() -> void {
    print(dup.Same())
}
""",
            "libs/com.test/dup/a.nv": """
package dup

public func Same() -> int {
    return 1
}
""",
            "libs/com.test/dup/b.nv": """
package dup

public func Same() -> int {
    return 2
}
""",
        },
        "already defined",
    ),
    (
        "project_library_main",
        "test/lib-main",
        {
            "src/main.nv": """
package main

import { "com.test/lib" }

func main() -> void {
}
""",
            "libs/com.test/lib/lib.nv": """
package lib

func main() -> void {
}
""",
        },
        "only allowed",
    ),
    (
        "project_alias_collision",
        "test/alias-collision",
        {
            "src/main.nv": """
package main

import {
    "com.test/a"
    "com.test/b"
}

func main() -> void {
}
""",
            "libs/com.test/a/a.nv": """
package util

public func A() -> int {
    return 1
}
""",
            "libs/com.test/b/b.nv": """
package util

public func B() -> int {
    return 2
}
""",
        },
        "duplicate import alias",
    ),
    (
        "project_top_level_statement",
        "test/top-level",
        {
            "src/main.nv": """
package main

import { "com.test/bad" }

func main() -> void {
}
""",
            "libs/com.test/bad/bad.nv": """
package bad

print("bad")
""",
        },
        "top level",
    ),
    (
        "project_main_with_params",
        "test/main-params",
        {
            "src/main.nv": """
package main

func main(x: int) -> void {
}
""",
        },
        "no parameters",
    ),
    (
        "project_unknown_alias",
        "test/unknown-alias",
        {
            "src/main.nv": """
package main

func main() -> void {
    x.Foo()
}
""",
        },
        "unknown package alias",
    ),
    (
        "project_invalid_import_path",
        "test/bad-import",
        {
            "src/main.nv": """
package main

import { "../evil" }

func main() -> void {
}
""",
        },
        "invalid import path",
    ),
]


def write_project(
    directory: Path,
    name: str,
    project_name: str,
    files: dict,
) -> Path:
    root = directory / name
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.strip() + "\n", encoding="utf-8")
    (root / "nova.pro").write_text(
        f'project_name: "{project_name}"\n', encoding="utf-8"
    )
    return root


def run_project_case(
    directory: Path,
    name: str,
    project_name: str,
    files: dict,
) -> str:
    root = write_project(directory, name, project_name, files)
    suffix = ".exe" if os.name == "nt" else ""
    executable = directory / f"{name}{suffix}"
    _compile_to(root / "src" / "main.nv", executable, "2")

    process = subprocess.run(
        [str(executable)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if process.returncode != 0:
        raise AssertionError(f"program exited with {process.returncode}: {process.stderr}")
    return process.stdout


def run_init_case(directory: Path) -> str:
    root = directory / "init-project"
    root.mkdir()
    environment = os.environ.copy()
    old_path = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = str(ROOT) + (os.pathsep + old_path if old_path else "")
    process = subprocess.run(
        [sys.executable, "-m", "nova", "project", "init", "demo/app"],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
    )
    if process.returncode != 0:
        raise AssertionError(f"project init failed: {process.stderr}")
    for relative in ("nova.pro", "src/main.nv", "libs", "c/.gitkeep"):
        if not (root / relative).exists():
            raise AssertionError(f"project init did not create {relative}")

    suffix = ".exe" if os.name == "nt" else ""
    executable = directory / f"init-project{suffix}"
    _compile_to(root / "src" / "main.nv", executable, "2")
    result = subprocess.run(
        [str(executable)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        raise AssertionError(f"generated project exited with {result.returncode}")
    return result.stdout


def run_internal_error_handler_case() -> None:
    import contextlib
    import io
    from unittest import mock

    from nova import cli

    stderr = io.StringIO()
    with mock.patch.object(cli, "main", side_effect=RuntimeError("boom")):
        with contextlib.redirect_stderr(stderr):
            code = cli.entrypoint()
    output = stderr.getvalue()
    if code != 1:
        raise AssertionError(f"unexpected exit code {code}")
    if "internal compiler error: boom" not in output:
        raise AssertionError(f"missing internal error message: {output!r}")
    if "Traceback" in output:
        raise AssertionError(f"traceback leaked to stderr: {output!r}")


def run_case(directory: Path, name: str, source: str) -> str:
    source_path = directory / f"{name}.nv"
    source_path.write_text(assemble(source), encoding="utf-8")
    suffix = ".exe" if os.name == "nt" else ""
    executable = directory / f"{name}{suffix}"

    _compile_to(source_path, executable, "2")

    process = subprocess.run(
        [str(executable)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if process.returncode != 0:
        raise AssertionError(f"program exited with {process.returncode}: {process.stderr}")
    return process.stdout


def run_runtime_failure_case(
    directory: Path,
    name: str,
    source: str,
    expected_message: str,
) -> None:
    source_path = directory / f"{name}.nv"
    source_path.write_text(assemble(source), encoding="utf-8")
    suffix = ".exe" if os.name == "nt" else ""
    executable = directory / f"{name}{suffix}"

    _compile_to(source_path, executable, "2")

    process = subprocess.run(
        [str(executable)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if process.returncode == 0:
        raise AssertionError("program unexpectedly exited successfully")
    if expected_message not in process.stderr:
        raise AssertionError(
            f"stderr {process.stderr!r} lacks {expected_message!r}"
        )


def run_standalone_ffi_case(
    directory: Path,
    name: str,
    source: str,
    c_source: str,
) -> str:
    source_path = directory / f"{name}.nv"
    source_path.write_text(source, encoding="utf-8")
    c_path = directory / f"{name}.c"
    c_path.write_text(c_source, encoding="utf-8")
    suffix = ".exe" if os.name == "nt" else ""
    executable = directory / f"{name}{suffix}"

    _compile_to(
        source_path,
        executable,
        "2",
        c_sources=[str(c_path)],
        link_flags=["-lm"],
    )

    process = subprocess.run(
        [str(executable)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if process.returncode != 0:
        raise AssertionError(f"program exited with {process.returncode}: {process.stderr}")
    return process.stdout


def main() -> int:
    failures = 0
    total = 0

    with tempfile.TemporaryDirectory(prefix="nova-tests-") as temporary:
        directory = Path(temporary)

        for name, source, expected in POSITIVE:
            total += 1
            try:
                actual = run_case(directory, name, source)
                if actual != expected:
                    raise AssertionError(f"expected {expected!r}, got {actual!r}")
                print(f"  PASS  {name}")
            except Exception as exc:  # noqa: BLE001 - test harness
                failures += 1
                print(f"  FAIL  {name}: {exc}")

        for name, source, c_source, expected in STANDALONE_FFI:
            total += 1
            try:
                actual = run_standalone_ffi_case(directory, name, source, c_source)
                if actual != expected:
                    raise AssertionError(f"expected {expected!r}, got {actual!r}")
                print(f"  PASS  {name}")
            except Exception as exc:  # noqa: BLE001 - test harness
                failures += 1
                print(f"  FAIL  {name}: {exc}")

        for name, source, expected_message in RUNTIME_FAILURES:
            total += 1
            try:
                run_runtime_failure_case(
                    directory, name, source, expected_message
                )
                print(f"  PASS  {name}")
            except Exception as exc:  # noqa: BLE001 - test harness
                failures += 1
                print(f"  FAIL  {name}: {exc}")

        for name, source, expected_message in NEGATIVE:
            total += 1
            source_path = directory / f"{name}.nv"
            source_path.write_text(assemble(source), encoding="utf-8")
            try:
                _compile_to(source_path, directory / "never.exe", "0")
            except NovaError as exc:
                if expected_message in exc.message:
                    print(f"  PASS  {name}")
                else:
                    failures += 1
                    print(f"  FAIL  {name}: message {exc.message!r} lacks {expected_message!r}")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(f"  FAIL  {name}: unexpected {type(exc).__name__}: {exc}")
            else:
                failures += 1
                print(f"  FAIL  {name}: compilation unexpectedly succeeded")

        for name, source, expected_message in RAW_NEGATIVE:
            total += 1
            source_path = directory / f"{name}.nv"
            source_path.write_text(source, encoding="utf-8")
            try:
                _compile_to(source_path, directory / "never.exe", "0")
            except NovaError as exc:
                if expected_message in exc.message:
                    print(f"  PASS  {name}")
                else:
                    failures += 1
                    print(f"  FAIL  {name}: message {exc.message!r} lacks {expected_message!r}")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(f"  FAIL  {name}: unexpected {type(exc).__name__}: {exc}")
            else:
                failures += 1
                print(f"  FAIL  {name}: compilation unexpectedly succeeded")

        for name, project_name, files, expected in PROJECT_POSITIVE:
            total += 1
            try:
                actual = run_project_case(directory, name, project_name, files)
                if actual != expected:
                    raise AssertionError(f"expected {expected!r}, got {actual!r}")
                print(f"  PASS  {name}")
            except Exception as exc:  # noqa: BLE001 - test harness
                failures += 1
                print(f"  FAIL  {name}: {exc}")

        for name, project_name, files, expected_message in PROJECT_NEGATIVE:
            total += 1
            root = write_project(directory, name, project_name, files)
            try:
                _compile_to(root / "src" / "main.nv", directory / "never.exe", "0")
            except NovaError as exc:
                if expected_message in exc.message:
                    print(f"  PASS  {name}")
                else:
                    failures += 1
                    print(f"  FAIL  {name}: message {exc.message!r} lacks {expected_message!r}")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(f"  FAIL  {name}: unexpected {type(exc).__name__}: {exc}")
            else:
                failures += 1
                print(f"  FAIL  {name}: compilation unexpectedly succeeded")

        total += 1
        try:
            actual = run_init_case(directory)
            if actual != "Hello from demo/app!\n":
                raise AssertionError(f"unexpected init output {actual!r}")
            print("  PASS  project_init_cli")
        except Exception as exc:  # noqa: BLE001 - test harness
            failures += 1
            print(f"  FAIL  project_init_cli: {exc}")

        total += 1
        try:
            run_internal_error_handler_case()
            print("  PASS  internal_error_handler")
        except Exception as exc:  # noqa: BLE001 - test harness
            failures += 1
            print(f"  FAIL  internal_error_handler: {exc}")

    print()
    print(f"{total - failures}/{total} tests passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
