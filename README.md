# Nova

**Nova** — компактный статически типизированный язык программирования, который
компилируется в **нативный машинный код через LLVM**.

Фронтенд (лексер, парсер, загрузчик пакетов, проверка типов) написан на Python,
кодогенерация идёт в LLVM IR; дальше LLVM оптимизирует программу (`-O2`),
собирает объектный файл и линкует его в обычный `.exe`. Python в рантайме не
нужен — на выходе получается самостоятельный исполняемый файл.

```nova
package main

func main() -> void {
    var name: string = "Nova"
    var version: int = 1

    print("Hello from", name + "!")
    print("version:", version)
}
```

Если сохранить этот код в `hello.nv`:

```console
$ nova run hello.nv
Hello from Nova!
version: 1
```

---

## Возможности (v0.2)

* Базовые типы: `int` (64-битный знаковый), `float` (IEEE-754 double), `bool`, `string`, `error`.
* Объявление переменных: `var x: int = 123` (тип обязателен, инициализатор обязателен).
* Присваивание: `x = x + 1`.
* `print(...)` — печатает значения через пробел и добавляет перевод строки.
* Функции: `func name(a: int) -> int { ... }`, `return`, рекурсия и взаимная рекурсия.
* Несколько возвращаемых значений: `-> int, string` и `var a: int, b: string = f()`.
* `void`-функции для побочных эффектов.
* **Пакеты и импорты в стиле Go**: префикс `project_name` ведёт в `src/`,
  остальные импорты — в `libs/`.
* **Приватность на уровне пакета**: обычные функции видны всем файлам пакета,
  `public func` нужен для вызова из другого пакета.
* **Проекты**: `nova project init`, каталоги `src/` и `libs/`, файл `nova.pro`.
* **C FFI**: `extern func` вызывает функции из C; C-файлы проекта в `c/`
  собираются и линкуются автоматически.
* **Точка входа** — `func main() -> void` в пакете `main`.
* Арифметика: `+ - * / %`, унарный `-`. Переполнение `int`, деление на ноль и
  остаток на ноль проверяются и завершают программу с ошибкой.
* Сравнения: `== != < <= > >=` (строки сравниваются по содержимому).
* Логика: `&& || !` и синонимы `and or not` (с коротким замыканием).
* Конкатенация строк через `+`.
* **Ошибки**: `errors.New("текст")` создаёт значение типа `error`; текст ошибки
  доступен только через `err.Message()` и имеет тип `string`. Ошибку можно
  проверить на отсутствие: `err == nil` или `err != nil`.
* **Публичные пакетные переменные**: `public var ErrNotPermission: error = ...`
  экспортирует значение; после импорта оно доступно как `fs.ErrNotPermission`.
* Управление: блоки `{ }`, `if / else if / else`, `while`, `for`, `break`,
  `continue`.
* Комментарии: `// ...` и `/* ... */`.
* **Массивы**: `int[]`, `float[]`, `bool[]`, `string[]`, `any[]`, литералы
  `[1, 2, 3]`, индексация `xs[i]`, присваивание `xs[i] = value`, встроенная
  функция `len`.
* **Цикл `for`**: `for (var i: int = 0; i < n; i = i + 1) { ... }`.
* **Тип `any`**: хранение и печать значений `int`, `float`, `bool` или `string`.
  Массивы в `any` не помещаются — для них есть отдельные типы `T[]`.
* **Variadic-параметры**: `func f(values: int...)` принимает любое число
  аргументов и видит их как массив.
* **Встроенная функция `type(x)`**: возвращает строку с типом значения.
* **Сборщик мусора**: `gc()` освобождает недостижимые строки, массивы и `any`;
  аллокации автоматически запускают сборку при превышении порога.
* **Редактор**: LSP-сервер `nova lsp` и расширение VS Code с подсветкой `.nv` /
  `nova.pro`, автодополнением, сигнатурами, переходом к определению по
  `Ctrl+Click` и документацией из комментариев при наведении.

## Требования

* **Python 3.10+** и пакет `llvmlite` (биндинги к LLVM):
  ```console
  python -m pip install llvmlite
  ```
* **LLVM / clang** (проверено на LLVM 23): нужен `clang` и встроенный `lld`.
  ```console
  winget install LLVM.LLVM
  ```
* **Windows:** для линковки нужны библиотеки MinGW-w64 (MSYS2). Компилятор сам
  ищет их в `C:\msys64\mingw64`, `C:\msys64\ucrt64`, `C:\mingw64`.
  ```console
  winget install MSYS2.MSYS2
  ```
  (или `pacman -S mingw-w64-x86_64-gcc` внутри MSYS2).

Пути можно переопределить переменными окружения `NOVA_CLANG` (путь к `clang.exe`)
и `NOVA_MINGW` (корень MinGW-w64).

### Windows: готовый MSI

Для установки без ручной настройки Python, LLVM и MinGW можно собрать
самодостаточный MSI:

```console
python installer\build_installer.py
```

Результат — `installer\dist\Nova-0.2.0-x64.msi` (около 109 МБ). Установщик
ставит Nova в `C:\Program Files\Nova`, добавляет `bin` в системный `PATH`,
кладёт рядом Python, llvmlite, clang/lld и заголовки/библиотеки MinGW-w64, а
также регистрирует `.nv` как `Nova.SourceFile` с иконкой `nova.ico`
(сгенерирована из `nova.svg`) и типом `Исходный файл nova`. Удаление — через
«Программы и компоненты».

MSI требует прав администратора и не назначает редактор для `.nv` по
умолчанию: тип и иконка регистрируются, а редактор выбирается через
«Открыть с помощью». Подробности сборки — в `installer/README.md`.

## Установка CLI

Команда `nova` ставится как console script:

```console
python -m pip install -e .
nova --version
```

Без установки те же команды доступны так:

```console
python -m nova ...
python novac.py ...
```

`novac.py` оставлен как совместимая точка входа.

## Быстрый старт

### Новый проект

```console
$ mkdir hello-nova
$ cd hello-nova
$ nova project init me/hello
Initialized Nova project 'me/hello' in ...
  ...\nova.pro
  ...\src\main.nv
  ...\libs
  ...\libs\.gitkeep
  ...\c
  ...\c\.gitkeep

$ nova run
Hello from me/hello!
```

`nova project init <name>` инициализирует **текущий** каталог и создаёт:

```
nova.pro
src/
  main.nv
libs/
c/
```

### Отдельный файл

```console
# собрать и сразу запустить
nova run examples/hello.nv

# собрать самостоятельный exe
nova build examples/fizzbuzz.nv -o fizzbuzz.exe

# только проверить синтаксис, пакеты и типы
nova check examples/types.nv

# посмотреть сгенерированный LLVM IR
nova ir examples/hello.nv
```

Внутри проекта аргумент-файл можно не указывать — тогда компилируется
`src/` текущего проекта:

```console
nova build
nova run
nova check
nova ir
```

`build` понимает флаги:

| Флаг | Значение |
| --- | --- |
| `-o, --output` | путь к исполняемому файлу |
| `-O0 … -O3` | уровень оптимизации LLVM (по умолчанию `-O2`) |
| `--emit-ir` | напечатать LLVM IR во время сборки |
| `--save-ir PATH` | сохранить LLVM IR в файл |
| `-v, --verbose` | показать детали сборки |
| `--c-source PATH` | дополнительный C-файл для сборки (можно повторять) |
| `--c-flag FLAG` | флаг clang для C-файлов (можно повторять) |
| `--link-arg ARG` | дополнительный аргумент линковщику, например `-lm` (можно повторять) |

Если значение `--c-flag` или `--link-arg` начинается с `-`, используйте форму
`--link-arg=-lm` / `--c-flag=-DDEBUG`, чтобы Nova не приняла его за свою опцию.

## Проекты

```
my-project/
  nova.pro              имя проекта
  src/
    main.nv             пакет main, содержит func main
    helper.nv           другие файлы пакета main (необязательно)
    utils/
      utils.nv          внутренний пакет: импорт "me/hello/utils"
  libs/
    com.example/math/   внешний пакет: импорт "com.example/math"
      math.nv
    com.example/text/
      text.nv
  c/
    ffi.c               C-функции для extern-объявлений (необязательно)
    include/            заголовки, если нужны
```

`nova.pro` хранит простое имя проекта:

```
project_name: "me/hello"
```

`project_name` используется для имени исполняемого файла по умолчанию
(`build/me_hello.exe`), для имени LLVM-модуля и как **префикс импортов**
внутренних пакетов из `src/`.

## Пакеты и импорты

**Каждый** `.nv`-файл начинается с объявления пакета (комментарии перед ним допустимы):

```nova
package main
```

Пакет — это каталог с `.nv`-файлами (без рекурсии). Все файлы одного каталога
должны объявлять одно и то же имя пакета. Функции всех файлов пакета образуют
одно пространство имён; повтор имени — ошибка.

Импорты **файловые**, как в Go: директива `import` действует только в том файле,
где написана.

```nova
package main

import {
    "com.example/math"
    "com.example/text" as txt
}

func main() -> void {
    print(math.Add(2, 3))
    txt.Say("hi")
}
```

Путь импорта разрешается по двум правилам:

1. Если путь начинается с `project_name` (граница — `/`), остаток ищется
   в `src/`. Это внутренние пакеты проекта.
2. Иначе путь ищется в `libs/`. Это внешние/сторонние пакеты.

Например, для `project_name: "me/hello"`:

```
"me/hello/utils"     ->  src/utils/
"me/hello/plas"      ->  src/plas/
"com.example/math"   ->  libs/com.example/math/
"com.nova/lib1/v1"   ->  libs/com.nova/lib1/v1/
```

Внутренний пакет используется так:

```nova
package main

import "me/hello/utils"

func main() -> void {
    utils.Greet()
}
```

Импортировать сам корень проекта (`"me/hello"`) нельзя: в `src/` лежит
пакет `main`, а `main` нельзя импортировать как библиотеку.

Псевдоним по умолчанию — **имя пакета**, объявленное в импортируемом каталоге,
а не имя каталога:

```nova
// libs/com.nova/lib1/v1/main.nv
package lv1

public func Hello() -> void {
    print("Hello")
}
```

```nova
package main

import { "com.nova/lib1/v1" }

func main() -> void {
    lv1.Hello()          // псевдоним взят из "package lv1"
}
```

Если два пакета имеют одинаковое имя, задайте псевдонимы через `as`:

```nova
import {
    "com.example/a" as one
    "com.example/b" as two
}
```

### Приватность

* `func name(...)` — приватная функция: видна **всем файлам своего пакета**, но
  не другим пакетам.
* `public func name(...)` — экспортируется для вызова из других пакетов.

```nova
// libs/com.example/util/value.nv
package util

public func Value() -> int {
    return helper()      // приватная функция того же пакета
}
```

```nova
// libs/com.example/util/helper.nv
package util

func helper() -> int {
    return 42
}
```

Вызов `util.helper()` из другого пакета — ошибка компиляции.

### Циклы импортов

Циклы между пакетами запрещены: если `a` импортирует `b`, а `b` импортирует `a`,
компилятор сообщит `import cycle: ...`. Рекурсия и взаимная рекурсия **внутри
одного пакета** при этом разрешены.

Другие ограничения импортов:

* нет транзитивных импортов: каждый файл импортирует то, что использует;
* нет wildcard-импортов и `from ... import ...`;
* нет реэкспорта функций;
* импорт указывает на каталог, а не на отдельный файл.

## Редактор и LSP

В проекте есть два способа использовать Nova в редакторе:

1. **LSP-сервер** — команда `nova lsp` (или `python -m nova lsp`). Она говорит
   по JSON-RPC через stdin/stdout и не печатает ничего лишнего, поэтому её можно
   подключить к любому LSP-клиенту.
2. **Расширение VS Code** — каталог `vscode-extension/`. Оно добавляет
   грамматики для `.nv` и `nova.pro`, иконку `nova.svg` для обоих типов файлов,
   автодополнение, hover-документацию, сигнатуры и переходы к определениям.

Поддерживаются:

* подсказки ключевых слов, типов, функций текущего пакета, импортированных
  пакетов и локальных переменных;
* `Ctrl+Click` / `F12` для функций и переменных, включая `alias.Func()` из
  `libs/` и внутренних пакетов;
* hover для функций и переменных: сигнатура и комментарий, расположенный
  непосредственно перед объявлением;
* подсказка сигнатуры при вводе аргументов;
* диагностика синтаксических ошибок.

Индекс учитывает `nova.pro`, `src/`, `libs/`, файловые импорты, псевдонимы
`as`, правила видимости `public` и имена пакетов. Файлы индексируются по
отдельности, поэтому синтаксическая ошибка в одном файле не отключает
навигацию и подсказки в остальных.

### Установка расширения

```console
python -m pip install -e .
cd vscode-extension
npm install
npx @vscode/vsce package
code --install-extension nova-language-0.2.0.vsix
```

Для разработки расширения можно открыть каталог `vscode-extension` в VS Code и
нажать `F5` — запустится Extension Development Host.

Если команда `nova` не находится в `PATH` VS Code, укажите настройки:

```json
{
  "nova.server.command": "python",
  "nova.server.args": ["-m", "nova", "lsp"]
}
```

Для виртуального окружения используйте полный путь к его `python`.

## C FFI

Nova умеет вызывать функции, написанные на C. Объявление `extern func` не имеет
тела:

```nova
package main

extern func c_add(a: int, b: int) -> int
extern func square_root(x: float) -> float as "c_sqrt"
extern func c_label() -> string
extern func format_number(value: int) -> owned string
public extern func c_echo(s: string) -> void
```

* `as "имя"` задаёт C-символ, если он отличается от имени Nova.
* `public extern func` разрешает вызов из другого пакета; обычный `extern func`
  виден только внутри своего пакета.
* У extern-функции не может быть тела и нескольких возвращаемых значений.
* Её нельзя назвать `main`, а C-символ не может быть `main` или начинаться с
  `nova_` (эти имена зарезервированы компилятором).
* Имена C-символов должны быть уникальны во всей программе.
* `owned` перед `string` (или после него) означает, что C вернула строку,
  выделенную через `malloc`. Nova забирает владение и освобождает её через GC,
  когда строка становится недостижимой.

C-файлы проекта лежат в каталоге `c/` (файлы ищутся рекурсивно):

```console
my-project/
  nova.pro
  src/main.nv
  c/ffi.c
```

```c
#include <stdint.h>

int64_t c_add(int64_t a, int64_t b) {
    return a + b;
}
```

Функция в C должна иметь внешнее связывание (не `static`), иначе `extern`
не найдёт её при линковке.

`nova build` и `nova run` автоматически компилируют все `c/**/*.c` и линкуют
получившиеся объектные файлы с программой. `nova check` и `nova ir` C-файлы не
компилируют.

Для отдельного `.nv`-файла C-источник передаётся явно:

```console
nova run --c-source shim.c hello.nv
nova build --c-source shim.c hello.nv -o hello.exe
```

Дополнительные флаги:

```console
# аргумент линковщику (например, libm)
nova run --link-arg=-lm

# define для C-компилятора
nova build --c-flag=-DDEBUG

# флаги можно повторять
nova run --c-source one.c --c-source two.c --link-arg=-lfoo
```

Каталог `c/`, `c/include` (если он есть) и каталог каждого C-файла автоматически
добавляются в include path. Если значение `--c-flag` или `--link-arg` начинается
с `-`, используйте форму `--c-flag=-DDEBUG` / `--link-arg=-lm`.

### ABI

| Nova | C |
| --- | --- |
| `int` | `int64_t` (`long long`) |
| `float` | `double` |
| `bool` | `int` (0/1) |
| `string` | `const char *` (NUL-терминированный UTF-8) |
| `void` | `void` |

Строки не копируются. C не должен освобождать переданную строку, а указатель,
возвращённый из C без `owned`, должен быть не NULL и оставаться валидным, пока
Nova его использует. Такую память Nova не освобождает.

С `owned` действует другой контракт:

```c
#include <stdlib.h>
#include <stdio.h>

const char *format_number(int64_t value) {
    char *buffer = (char *)malloc(32);
    if (buffer == NULL) {
        return NULL;
    }
    snprintf(buffer, 32, "%lld", (long long)value);
    return buffer;
}
```

C-функция обязана выделить новую строку именно через `malloc` (или совместимый
аллокатор) и передать владение Nova. Не помечайте `owned` строковые литералы,
статические буферы, повторно используемые указатели и память, которую C
продолжает использовать или освобождает сама: GC вызовет для неё `free`, когда
строка станет недостижимой.

Ограничения первой версии: нет структур, указателей и callbacks;
C не может вызывать функции Nova. Данные передаются через аргументы и
возвращаемое значение C-функции. C-файлы не должны определять `main`.

Готовый пример — в [`ffi_example/`](ffi_example/).

## Точка входа

В пакете `main` должна быть ровно одна функция:

```nova
func main() -> void {
    // ...
}
```

Правила:

* `main` разрешена только в пакете `main`; библиотеки не могут её объявлять;
* `main` не может быть `public`;
* у `main` нет параметров, возвращаемый тип — `void`;
* операторы на верхнем уровне файла запрещены — весь исполняемый код находится
  внутри функций.

Компилятор генерирует внутри LLVM отдельную C-совместимую функцию `main`,
которая вызывает пользовательскую `main` и возвращает `0`.

## Синтаксис

Если не сказано иное, фрагменты ниже предполагают, что код находится внутри
`func main() -> void { ... }`.

### Переменные и типы

```nova
var count: int = 42
var pi: float = 3.14159
var running: bool = true
var title: string = "Nova"

count = count + 1        // переменные изменяемые
var ratio: float = count // int автоматически расширяется до float
```

Правила типов строгие: `var x: int = "hello"` — ошибка компиляции. Единственное
неявное преобразование — `int → float`.

### Операторы

```nova
var a: int = 2 + 3 * 4      // 14, обычный приоритет операторов
var b: int = 17 / 5         // 3, целочисленное деление
var c: int = 17 % 5         // 2
var d: float = 1 + 0.5      // 1.5

print(1 < 2, 2 == 2, 3 != 4)          // true true true
print(true && false, true || false)   // false true
print(not false)                      // true
print("no" + "va")                    // nova
print("no" + "va" == "nova")         // true
```

Строки неизменяемые. `+` для строк создаёт новую строку в куче (см. ограничения).

### Условия и циклы

```nova
func main() -> void {
    var i: int = 1

    while (i <= 15) {
        if (i % 15 == 0) {
            print("FizzBuzz")
        } else if (i % 3 == 0) {
            print("Fizz")
        } else if (i % 5 == 0) {
            print("Buzz")
        } else {
            print(i)
        }
        i = i + 1
    }
}
```

Тело `if`/`while`/`for` обязано быть блоком `{ ... }`. Условие обязано иметь тип
`bool`. Блоки создают область видимости, внутренняя переменная может затенять
внешнюю.

Цикл `for` использует C-подобный заголовок; любая из трёх частей может быть
пустой:

```nova
for (var i: int = 0; i < 10; i = i + 1) {
    if (i == 2) {
        continue        // перейти к i = i + 1
    }
    if (i == 8) {
        break           // выйти из цикла
    }
    print(i)
}
```

`break` завершает ближайший цикл, `continue` переходит к следующей итерации
ближайшего цикла. В `while` это возврат к проверке условия, в `for` — выполнение
`increment`. Оба оператора допустимы только внутри цикла.

### Функции

```nova
func add(a: int, b: int) -> int {
    return a + b
}

func greet(name: string) -> void {
    print("Hello,", name)
}

func main() -> void {
    print(add(2, 3))
    greet("Nova")
}
```

`func` объявляется только на верхнем уровне файла. Параметры — обычные изменяемые
переменные; типы обязательны. `return` пишется строчными буквами.

Имена параметров задаёте вы: в примере выше это `a` и `b`. `var` — ключевое
слово, поэтому параметр нельзя назвать `var`; используйте любое другое имя.

Несколько возвращаемых значений объявляются через запятую, а на месте вызова
связываются в несколько переменных:

```nova
func divmod(a: int, b: int) -> int, int {
    return a / b, a % b
}

func main() -> void {
    var quotient: int, remainder: int = divmod(17, 5)
    print(quotient, remainder)     // 3 2
}
```

Смешанные типы тоже работают, `int` автоматически расширяется до `float`:

```nova
func status(ok: bool, n: int) -> string, float {
    if (ok) {
        return "yes", n
    }
    return "no", n + 0.5
}

func main() -> void {
    var label: string, value: float = status(true, 3)
    print(label, value)            // yes 3.0
}
```

Рекурсия и взаимная рекурсия поддерживаются — сигнатуры всех функций пакета
собираются до проверки тел, поэтому порядок объявлений не важен:

```nova
func fact(n: int) -> int {
    if (n <= 1) {
        return 1
    }
    return n * fact(n - 1)
}

func main() -> void {
    print(fact(10))                // 3628800
}
```

Особенности:

* Функции одного пакета видны друг другу; для других пакетов нужен `public`.
* Функции **не видят** переменные других функций — передавайте их параметрами.
* Компилятор консервативно проверяет, что функция с возвращаемым значением
  возвращает его на всех путях (анализируются `return`, `if/else` и блоки).
* `void`-функция не может использоваться как значение.
* Функцию с несколькими результатами нельзя использовать в выражении —
  только как `var a: T, b: U = f(...)` или как отдельный вызов-оператор.

### print

```nova
print()                    // пустая строка
print(42)                  // 42
print(3.5)                 // 3.5
print(1.0)                 // 1.0
print(true)                // true
print("x =", 42, 3.5)      // x = 42 3.5  (аргументы через пробел)
```

## Как это работает

```
файлы проекта (.nv)
   │  nova/lexer.py       — токены, позиции, комментарии, строковые escape-последовательности
   ▼
 AST каждого файла
   │  nova/parser.py      — package, import, public func, вызовы alias.func(...)
   ▼
 пакеты и импорты
   │  nova/project.py     — загрузка src/ и libs/, проверка циклов, приватности,
   │                        манглирование имён и слияние в один AST
   ▼
 типизированный AST
   │  nova/checker.py     — таблицы символов, области видимости, вывод типов
   ▼
 LLVM IR
   │  nova/codegen.py     — llvmlite: функции, аллокации, control flow, вызовы рантайма
   ▼
 module.ll
   │  clang -O2          — оптимизация LLVM и генерация объектного кода
   ▼
 module.o  +  runtime.o  +  c/**/*.o
   │  runtime.c: print-функции, конкатенация и сравнение строк
   │  c/*.c: C-функции из extern-объявлений (если есть)
   │  clang + lld        — линковка
   ▼
 program.exe
```

LLVM IR можно посмотреть глазами:

```console
$ nova ir examples/hello.nv
; ModuleID = "hello"
target triple = "x86_64-w64-windows-gnu"

@nova.str.0 = internal constant [5 x i8] c"Nova\00"
...
define i32 @main() {
entry:
  call void @nova_0_main()
  ret i32 0
}
```

### Производительность

Переменные размещаются в `alloca` в entry-блоке, которые LLVM превращает в
регистры (mem2reg). Благодаря этому цикл на 100 млн итераций
(`examples/bench.nv`) выполняется примерно за **0.13 с**:

```console
$ nova build examples/bench.nv -o bench.exe
$ .\bench.exe
4999999950000000
```

## Структура проекта

```
novac.py              совместимая точка входа CLI
pyproject.toml        установка пакета и команда `nova`
nova/
  lexer.py            лексер
  parser.py           парсер (recursive descent)
  ast_nodes.py        узлы AST
  project.py          загрузчик проектов, пакетов и импортов, линковка
  checker.py          статическая типизация
  codegen.py          генерация LLVM IR (llvmlite)
  toolchain.py        поиск clang/MinGW, сборка и линковка
  runtime.c           рантайм на C (print, строки)
  cli.py              команды project / build / run / check / ir / lsp
  lsp.py              LSP-сервер (JSON-RPC, индексация, hover/definition)
examples/             примеры отдельных программ
project_example/      пример проекта с libs/ и импортами
ffi_example/          пример проекта с C FFI и каталогом c/
vscode-extension/     расширение VS Code: грамматики, иконка, LSP-клиент
tests/run_tests.py    end-to-end тесты (сборка + запуск + негативные кейсы)
tests/test_lsp.py     тесты LSP (hover, definition, completion, stdio)
docs/architecture.md  детали устройства компилятора
```

## Тесты

```console
$ python tests/run_tests.py
  PASS  hello
  ...
122/122 tests passed

$ python tests/test_lsp.py
  PASS  hover_definition_variables
  PASS  project_imports
  PASS  syntax_diagnostics
  PASS  stdio_transport
4/4 LSP tests passed
```

Каждый позитивный тест реально компилируется в exe и запускается; негативные
проверяют текст диагностики. Отдельный блок тестов собирает временные проекты с
`nova.pro`, `src/`, `libs/` и `c/` и проверяет импорты, псевдонимы, приватность,
циклы, C FFI и `nova project init`. LSP-тесты проверяют hover с комментариями,
переход к определению, автодополнение, импорты из `libs/`, диагностику и
JSON-RPC через stdio.

## Ограничения текущей версии

* Нет срезов, словарей и структур.
* GC консервативный и не перемещает объекты. Он сканирует стек, но может
  пропустить ссылку, которая в момент сборки находится только в регистре.
  Память C без `owned` не освобождается автоматически.
* `int / int` — целочисленное деление (усечение к нулю). Переполнение `int`,
  деление на ноль и остаток на ноль завершают программу с сообщением в
  `stderr`. `INT64_MIN / -1` считается переполнением, `INT64_MIN % -1` даёт `0`.
* `float` печатается через `%.15g`; целые значения получают суффикс `.0`.
* Пакет `main` плоский: `src/*.nv` — один пакет, подкаталоги `src/` — отдельные
  внутренние пакеты. Импорт всегда указывает на каталог целиком.
* C FFI первой версии поддерживает только `int`, `float`, `bool`, `string` и
  `void`; нет передачи структур, массивов и указателей, а также C→Nova
  callbacks. C-файлы не должны определять `main`.
* Диагностика и сообщения компилятора — на английском, документация — на русском.

## Дорожная карта

1. Строковые операции: срезы, поиск, Unicode.
2. Цикл по коллекции (`for x in xs`).
3. Улучшение GC: учёт регистров и арены для временных объектов.
4. Константы, `struct`/`enum`, pattern matching.
5. Self-hosting: компилятор Nova, написанный на Nova (см. `docs/architecture.md`).
