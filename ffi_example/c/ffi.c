#include <stdint.h>
#include <stdio.h>

/* Nova int maps to int64_t, float to double, bool to int (0/1),
 * string to const char *. */
int64_t c_add(int64_t a, int64_t b) {
    return a + b;
}

double c_scale(double x, int64_t n) {
    return x * (double)n;
}

int c_is_even(int64_t x) {
    return x % 2 == 0;
}

int c_not(int b) {
    return !b;
}

const char *c_label(void) {
    return "from C";
}

void c_echo(const char *s) {
    printf("C says: %s\n", s);
}
