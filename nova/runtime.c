/* Nova runtime library.
 *
 * Compiled once by clang and linked into every Nova executable.  The print
 * helpers take one typed argument each, so the language never needs a
 * variadic ABI for printing.
 */
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <windows.h>
#endif

/* Stack scanning uses a conservative frame-pointer range.  This avoids
   platform-specific stack limit APIs while still finding heap references. */

/* Forward declarations. */
void *nova_alloc(size_t size, int kind);
void nova_gc(void);

void nova_init_console(void) {
#ifdef _WIN32
    /* Nova strings are UTF-8; make Windows console output decode those bytes. */
    SetConsoleOutputCP(CP_UTF8);
#endif
}

static void nova_fail(const char *message) {
    fprintf(stderr, "nova: %s\n", message);
    exit(1);
}

long long nova_int_add(long long left, long long right) {
    long long result;
    if (__builtin_add_overflow(left, right, &result)) {
        nova_fail("integer overflow in addition");
    }
    return result;
}

long long nova_int_sub(long long left, long long right) {
    long long result;
    if (__builtin_sub_overflow(left, right, &result)) {
        nova_fail("integer overflow in subtraction");
    }
    return result;
}

long long nova_int_mul(long long left, long long right) {
    long long result;
    if (__builtin_mul_overflow(left, right, &result)) {
        nova_fail("integer overflow in multiplication");
    }
    return result;
}

long long nova_int_div(long long left, long long right) {
    if (right == 0) {
        nova_fail("division by zero");
    }
    if (left == LLONG_MIN && right == -1) {
        nova_fail("integer overflow in division");
    }
    return left / right;
}

long long nova_int_mod(long long left, long long right) {
    if (right == 0) {
        nova_fail("modulo by zero");
    }
    if (left == LLONG_MIN && right == -1) {
        return 0;
    }
    return left % right;
}

long long nova_int_neg(long long value) {
    if (value == LLONG_MIN) {
        nova_fail("integer overflow in negation");
    }
    return -value;
}

typedef struct {
    int tag;
    long long int_value;
    double float_value;
    const char *string_value;
} NovaAny;

void nova_print_i64(long long value) {
    printf("%lld", value);
}

void nova_print_f64(double value) {
    char buffer[64];
    int length;
    int is_special;

    /* NaN and infinities are printed without a trailing ".0". */
    is_special = value != value;                 /* nan */
    if (!is_special) {
        is_special = value > 1.7976931348623157e308 || value < -1.7976931348623157e308;
    }

    length = snprintf(buffer, sizeof(buffer), "%.15g", value);
    if (length < 0) {
        fputs("0.0", stdout);
        return;
    }

    /* Make floats visually distinct from ints: 1 -> 1.0, 3.5 stays 3.5. */
    if (!is_special && strpbrk(buffer, ".eEni") == NULL) {
        size_t used = strlen(buffer);
        if (used + 3 <= sizeof(buffer)) {
            memcpy(buffer + used, ".0", 3);  /* copies the NUL terminator too */
        }
    }

    fputs(buffer, stdout);
}

void nova_print_bool(int value) {
    fputs(value ? "true" : "false", stdout);
}

void nova_print_str(const char *value) {
    fputs(value ? value : "(null)", stdout);
}

void nova_print_space(void) {
    fputc(' ', stdout);
}

void nova_print_nl(void) {
    fputc('\n', stdout);
}

const char *nova_str_concat(const char *left, const char *right) {
    size_t left_len = strlen(left);
    size_t right_len = strlen(right);
    char *result = (char *)nova_alloc(left_len + right_len + 1, 0);

    if (result == NULL) {
        fputs("nova: out of memory while concatenating strings\n", stderr);
        exit(1);
    }

    memcpy(result, left, left_len);
    memcpy(result + left_len, right, right_len + 1);
    return result;
}

int nova_str_eq(const char *left, const char *right) {
    return strcmp(left, right) == 0;
}

const char *nova_error_new(const char *message) {
    const char *text = message ? message : "";
    size_t size = strlen(text) + 1;
    char *error = (char *)nova_alloc(size, 0);
    memcpy(error, text, size);
    return error;
}

const char *nova_error_message(const char *error) {
    return error ? error : "";
}

/* ------------------------------------------------------------------ */
/* Conservative mark-and-sweep allocator.                              */
/* ------------------------------------------------------------------ */

typedef struct NovaAlloc {
    void *ptr;
    size_t size;
    int kind;               /* 0=opaque/string, 1=str[] data, 2=any[] data, 3=any */
    int marked;
    void (*finalizer)(void *);
    struct NovaAlloc *next;
} NovaAlloc;

static NovaAlloc *nova_allocations = NULL;
static size_t nova_total_allocated = 0;

void *nova_alloc(size_t size, int kind) {
    if (nova_total_allocated > (1 << 20)) {
        nova_gc();
    }
    void *ptr = malloc(size);
    if (ptr == NULL) {
        fputs("nova: out of memory\n", stderr);
        exit(1);
    }
    NovaAlloc *node = (NovaAlloc *)malloc(sizeof(NovaAlloc));
    if (node == NULL) {
        fputs("nova: out of memory\n", stderr);
        exit(1);
    }
    node->ptr = ptr;
    node->size = size;
    node->kind = kind;
    node->marked = 0;
    node->finalizer = free;
    node->next = nova_allocations;
    nova_allocations = node;
    nova_total_allocated += size;
    return ptr;
}

static void nova_mark_pointer(void *pointer) {
    for (NovaAlloc *node = nova_allocations; node != NULL; node = node->next) {
        if (node->marked) {
            continue;
        }
        if (pointer >= node->ptr &&
            (char *)pointer < (char *)node->ptr + node->size) {
            node->marked = 1;
        }
    }
}

void nova_gc(void) {
    for (NovaAlloc *node = nova_allocations; node != NULL; node = node->next) {
        node->marked = 0;
    }

    void *sp = NULL;
    __asm__ volatile ("mov %%rsp, %0" : "=r"(sp));
    void *stack_low = sp;
    void *stack_high = (char *)sp + 256;

    if (stack_low != NULL && stack_high != NULL && stack_low < stack_high) {
        for (void **cursor = (void **)stack_low; cursor < (void **)stack_high; cursor++) {
            nova_mark_pointer(*cursor);
        }
    }

    /* A few tracing passes are enough for Nova's shallow heap graphs. */
    for (int pass = 0; pass < 4; pass++) {
        for (NovaAlloc *node = nova_allocations; node != NULL; node = node->next) {
            if (!node->marked) {
                continue;
            }
            if (node->kind == 1 || node->kind == 2) {
                size_t count = node->size / sizeof(void *);
                void **items = (void **)node->ptr;
                for (size_t i = 0; i < count; i++) {
                    nova_mark_pointer(items[i]);
                }
            } else if (node->kind == 3) {
                NovaAny *value = (NovaAny *)node->ptr;
                if (value != NULL && value->tag == 3) {
                    nova_mark_pointer((void *)value->string_value);
                }
            }
        }
    }

    NovaAlloc **previous = &nova_allocations;
    NovaAlloc *current = nova_allocations;
    while (current != NULL) {
        if (!current->marked) {
            if (current->finalizer != NULL) {
                current->finalizer(current->ptr);
            } else {
                free(current->ptr);
            }
            NovaAlloc *dead = current;
            *previous = current->next;
            current = current->next;
            nova_total_allocated -= dead->size;
            free(dead);
        } else {
            previous = &current->next;
            current = current->next;
        }
    }
}

long long nova_any_to_int(const NovaAny *value) {
    if (value == NULL || value->tag != 0) {
        fputs("nova: type assertion to int failed\n", stderr);
        exit(1);
    }
    return value->int_value;
}

double nova_any_to_float(const NovaAny *value) {
    if (value == NULL || value->tag != 1) {
        fputs("nova: type assertion to float failed\n", stderr);
        exit(1);
    }
    return value->float_value;
}

int nova_any_to_bool(const NovaAny *value) {
    if (value == NULL || value->tag != 2) {
        fputs("nova: type assertion to bool failed\n", stderr);
        exit(1);
    }
    return value->int_value != 0;
}

const char *nova_any_to_string(const NovaAny *value) {
    if (value == NULL || value->tag != 3) {
        fputs("nova: type assertion to string failed\n", stderr);
        exit(1);
    }
    return value->string_value ? value->string_value : "(null)";
}

const char *nova_own_string(const char *ptr) {
    if (ptr == NULL) {
        return ptr;
    }
    size_t size = strlen(ptr) + 1;
    NovaAlloc *node = (NovaAlloc *)malloc(sizeof(NovaAlloc));
    if (node == NULL) {
        fputs("nova: out of memory\n", stderr);
        exit(1);
    }
    node->ptr = (void *)ptr;
    node->size = size;
    node->kind = 0;
    node->marked = 0;
    node->finalizer = free;
    node->next = nova_allocations;
    nova_allocations = node;
    nova_total_allocated += size;
    return ptr;
}

const char *nova_type_name(const NovaAny *value) {
    if (value == NULL) {
        return "(null)";
    }
    switch (value->tag) {
        case 0: return "int";
        case 1: return "float";
        case 2: return "bool";
        case 3: return "string";
        default: return "any";
    }
}

void nova_print_any(const NovaAny *value) {
    if (value == NULL) {
        fputs("(null)", stdout);
        return;
    }
    switch (value->tag) {
        case 0:
            printf("%lld", value->int_value);
            break;
        case 1:
            nova_print_f64(value->float_value);
            break;
        case 2:
            fputs(value->int_value ? "true" : "false", stdout);
            break;
        case 3:
            fputs(value->string_value ? value->string_value : "(null)", stdout);
            break;
        default:
            fputs("(any)", stdout);
            break;
    }
}
