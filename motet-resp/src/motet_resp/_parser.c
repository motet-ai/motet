/*
 * Motet - Valkey gateway: compiled RESP framing
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-02
 *
 * Description:
 *     The two RESP framers the Valkey gateway runs on every byte it carries,
 *     written in C:
 *
 *     - ReplyParser finds where each upstream reply ends (RESP2 and RESP3,
 *       aggregates nested to any depth) and hands back the reply's original
 *       bytes and whether it is a push. It never builds a reply's values. A
 *       reply that arrives in pieces is resumed where the last piece ended:
 *       the values already passed are not read again.
 *     - CommandParser splits the client stream into commands, each a list of
 *       byte-string arguments (multibulk arrays, and the inline form a person
 *       types into redis-cli).
 *
 *     Both are iterators over what the bytes fed so far hold: iteration stops
 *     at the first incomplete value and goes on from there after the next
 *     feed. A value the peer gets wrong raises the exception class the parser
 *     was made with (motet.core.valkey_gateway.resp.ProtocolError).
 *
 * Usage:
 *     from motet_resp import ReplyParser
 *     parser = ReplyParser(ProtocolError)
 *     parser.feed(data)
 *     for raw, is_push in parser.replies(): ...
 *
 * Notes:
 *     - The limits and the accepted forms are the gateway's protocol: a bulk
 *       string over 512 MiB, an aggregate (or command) over 1,048,576 items,
 *       or a line over 64 KiB with no end yet is an error; lengths read as
 *       Python's int() reads bytes (surrounding ASCII whitespace, a sign,
 *       single underscores between digits, at most 4300 digits). The parity
 *       test (tests/unit/core/valkey_gateway/test_resp_parity.py) holds this
 *       file to a reference written in Python.
 *     - The two bytes after a bulk string's payload are skipped, not checked,
 *       as the gateway always has.
 *     - One parser serves one connection on one thread (the GIL is held
 *       throughout).
 */

#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <string.h>

#define MAX_BULK_BYTES (512LL * 1024 * 1024)
#define MAX_AGGREGATE_ITEMS (1024LL * 1024)
#define MAX_LINE ((Py_ssize_t)64 * 1024)
#define MAX_INT_DIGITS 4300
#define INT_CLAMP (1LL << 61)
#define SHRINK_ABOVE ((Py_ssize_t)1 << 20)
#define SHRINK_TO ((Py_ssize_t)64 * 1024)

/* --- the byte buffer: live bytes are data[start:end] --------------------- */

typedef struct {
    char *data;
    Py_ssize_t start;
    Py_ssize_t end;
    Py_ssize_t cap;
} Buffer;

static int
buffer_feed(Buffer *b, const char *src, Py_ssize_t n)
{
    if (n <= 0) {
        return 0;
    }
    if (b->start == b->end) {
        b->start = b->end = 0;
    }
    if (b->cap - b->end < n) {
        Py_ssize_t live = b->end - b->start;
        if (b->start > 0) {
            memmove(b->data, b->data + b->start, (size_t)live);
            b->start = 0;
            b->end = live;
        }
        if (b->cap - b->end < n) {
            if (n > PY_SSIZE_T_MAX - live) {
                PyErr_NoMemory();
                return -1;
            }
            Py_ssize_t need = live + n;
            Py_ssize_t cap = b->cap ? b->cap : 4096;
            while (cap < need) {
                cap = cap > PY_SSIZE_T_MAX / 2 ? need : cap * 2;
            }
            char *data = PyMem_Realloc(b->data, (size_t)cap);
            if (data == NULL) {
                PyErr_NoMemory();
                return -1;
            }
            b->data = data;
            b->cap = cap;
        }
    }
    memcpy(b->data + b->end, src, (size_t)n);
    b->end += n;
    return 0;
}

/* Drop the first n live bytes; give a large buffer back once it is empty. */
static void
buffer_consume(Buffer *b, Py_ssize_t n)
{
    b->start += n;
    if (b->start == b->end) {
        b->start = b->end = 0;
        if (b->cap > SHRINK_ABOVE) {
            char *data = PyMem_Realloc(b->data, (size_t)SHRINK_TO);
            if (data != NULL) {
                b->data = data;
                b->cap = SHRINK_TO;
            }
        }
    }
}

static void
buffer_free(Buffer *b)
{
    PyMem_Free(b->data);
    b->data = NULL;
    b->start = b->end = b->cap = 0;
}

static int
buffer_feed_object(Buffer *b, PyObject *data)
{
    if (PyBytes_CheckExact(data)) {
        return buffer_feed(b, PyBytes_AS_STRING(data), PyBytes_GET_SIZE(data));
    }
    Py_buffer view;
    if (PyObject_GetBuffer(data, &view, PyBUF_SIMPLE) < 0) {
        return -1;
    }
    int rc = buffer_feed(b, (const char *)view.buf, view.len);
    PyBuffer_Release(&view);
    return rc;
}

/* --- lines and lengths ---------------------------------------------------- */

#define FOUND 1
#define INCOMPLETE 0
#define FAILED (-1)

/* The index of the "\r\n" that ends the line starting at pos, in d[pos:end]. */
static int
find_line(PyObject *error, const char *d, Py_ssize_t pos, Py_ssize_t end, Py_ssize_t *line_end)
{
    Py_ssize_t p = pos;
    while (p < end) {
        const char *cr = memchr(d + p, '\r', (size_t)(end - p));
        if (cr == NULL) {
            break;
        }
        Py_ssize_t i = cr - d;
        if (i + 1 >= end) {
            break;
        }
        if (d[i + 1] == '\n') {
            *line_end = i;
            return FOUND;
        }
        p = i + 1;
    }
    if (end - pos > MAX_LINE) {
        PyErr_SetString(error, "line too long");
        return FAILED;
    }
    return INCOMPLETE;
}

static inline int
is_space(char c)
{
    return c == ' ' || c == '\t' || c == '\n' || c == '\r' || c == '\x0b' || c == '\x0c';
}

/* A length as Python's int() reads bytes; its magnitude clamped at 2**61. 0 on success. */
static int
read_int(const char *s, Py_ssize_t n, long long *out)
{
    Py_ssize_t i = 0, j = n;
    while (i < j && is_space(s[i])) {
        i++;
    }
    while (j > i && is_space(s[j - 1])) {
        j--;
    }
    int negative = 0;
    if (i < j && (s[i] == '+' || s[i] == '-')) {
        negative = s[i] == '-';
        i++;
    }
    long long value = 0;
    Py_ssize_t digits = 0;
    int after_digit = 0;
    for (; i < j; i++) {
        char c = s[i];
        if (c >= '0' && c <= '9') {
            if (value < INT_CLAMP) {
                value = value * 10 + (c - '0');
                if (value > INT_CLAMP) {
                    value = INT_CLAMP;
                }
            }
            digits++;
            after_digit = 1;
        }
        else if (c == '_' && after_digit) {
            after_digit = 0;
        }
        else {
            return -1;
        }
    }
    if (!after_digit || digits > MAX_INT_DIGITS) {
        return -1;
    }
    *out = negative ? -value : value;
    return 0;
}

static int
read_length(PyObject *error, const char *s, Py_ssize_t n, long long *out)
{
    if (read_int(s, n, out) == 0) {
        return 0;
    }
    PyObject *head = PyBytes_FromStringAndSize(s, n < 20 ? n : 20);
    if (head != NULL) {
        PyErr_Format(error, "bad length %R", head);
        Py_DECREF(head);
    }
    return -1;
}

/* --- ReplyParser ---------------------------------------------------------- */

typedef struct {
    PyObject_HEAD
    Buffer buf;
    PyObject *error;
    /* The reply in progress (it starts at buf.start): where its next value
       starts, relative to buf.start, and the items each open aggregate still
       has to come, innermost last. */
    Py_ssize_t scan;
    Py_ssize_t depth;
    long long *stack;
    Py_ssize_t stack_cap;
} ReplyParser;

static int
reply_push(ReplyParser *self, long long items)
{
    if (self->depth == self->stack_cap) {
        Py_ssize_t cap = self->stack_cap ? self->stack_cap * 2 : 16;
        long long *stack = PyMem_Realloc(self->stack, (size_t)cap * sizeof(long long));
        if (stack == NULL) {
            PyErr_NoMemory();
            return -1;
        }
        self->stack = stack;
        self->stack_cap = cap;
    }
    self->stack[self->depth++] = items;
    return 0;
}

static PyObject *
reply_next(ReplyParser *self)
{
    Buffer *b = &self->buf;
    if (b->start == b->end) {
        return NULL;
    }
    const char *d = b->data;
    const Py_ssize_t base = b->start, end = b->end;
    Py_ssize_t pos = base + self->scan;
    for (;;) {
        if (pos >= end) {
            goto incomplete;
        }
        const unsigned char kind = (unsigned char)d[pos];
        Py_ssize_t line_end;
        int found = find_line(self->error, d, pos + 1, end, &line_end);
        if (found == FAILED) {
            goto failed;
        }
        if (found == INCOMPLETE) {
            goto incomplete;
        }
        const char *header = d + pos + 1;
        const Py_ssize_t header_len = line_end - (pos + 1);
        Py_ssize_t next = line_end + 2;
        long long items = 0;
        long long n;
        switch (kind) {
        case '+': case '-': case ':': case ',': case '#': case '_': case '(':
            break;
        case '$': case '=': case '!':
            if (read_length(self->error, header, header_len, &n) < 0) {
                goto failed;
            }
            if (n >= 0) {
                if (n > MAX_BULK_BYTES) {
                    PyErr_SetString(self->error, "bulk too large");
                    goto failed;
                }
                if (next + (Py_ssize_t)n + 2 > end) {
                    goto incomplete;
                }
                next += (Py_ssize_t)n + 2;
            }
            break;
        case '*': case '%': case '~': case '>': case '|':
            if (read_length(self->error, header, header_len, &n) < 0) {
                goto failed;
            }
            if (n >= 0) {
                if (kind == '%' || kind == '|') {
                    n *= 2;
                }
                if (n > MAX_AGGREGATE_ITEMS) {
                    PyErr_SetString(self->error, "aggregate too large");
                    goto failed;
                }
                items = n;
            }
            break;
        default:
            PyErr_Format(self->error, "unknown RESP type byte %d", (int)kind);
            goto failed;
        }
        pos = next;
        if (items > 0) {
            if (reply_push(self, items) < 0) {
                goto failed;
            }
            continue;
        }
        /* One value is whole: close every aggregate it was the last item of. */
        while (self->depth > 0 && --self->stack[self->depth - 1] == 0) {
            self->depth--;
        }
        if (self->depth == 0) {
            break;
        }
    }
    PyObject *raw = PyBytes_FromStringAndSize(d + base, pos - base);
    if (raw == NULL) {
        return NULL;
    }
    PyObject *out = PyTuple_Pack(2, raw, d[base] == '>' ? Py_True : Py_False);
    Py_DECREF(raw);
    if (out == NULL) {
        return NULL;
    }
    self->scan = 0;
    self->depth = 0;
    buffer_consume(b, pos - base);
    return out;

incomplete:
    self->scan = pos - base;
    return NULL;

failed:
    /* The next call reads this reply from its start again, and fails the same way. */
    self->scan = 0;
    self->depth = 0;
    return NULL;
}

static PyObject *
reply_feed(ReplyParser *self, PyObject *data)
{
    if (buffer_feed_object(&self->buf, data) < 0) {
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject *
self_iter(PyObject *self, PyObject *Py_UNUSED(ignored))
{
    return Py_NewRef(self);
}

static PyObject *
reply_pending(ReplyParser *self, PyObject *Py_UNUSED(ignored))
{
    return PyLong_FromSsize_t(self->buf.end - self->buf.start);
}

static int
reply_init(ReplyParser *self, PyObject *args, PyObject *kwds)
{
    PyObject *error;
    static char *kwlist[] = {"error", NULL};
    if (!PyArg_ParseTupleAndKeywords(args, kwds, "O:ReplyParser", kwlist, &error)) {
        return -1;
    }
    if (!PyExceptionClass_Check(error)) {
        PyErr_SetString(PyExc_TypeError, "error must be an exception class");
        return -1;
    }
    Py_XSETREF(self->error, Py_NewRef(error));
    return 0;
}

static void
reply_dealloc(ReplyParser *self)
{
    buffer_free(&self->buf);
    PyMem_Free(self->stack);
    Py_XDECREF(self->error);
    Py_TYPE(self)->tp_free((PyObject *)self);
}

static PyMethodDef reply_methods[] = {
    {"feed", (PyCFunction)reply_feed, METH_O, "Add bytes read from the upstream."},
    {"replies", (PyCFunction)self_iter, METH_NOARGS,
     "Iterate the whole replies held, each as (raw bytes, is_push)."},
    {"pending", (PyCFunction)reply_pending, METH_NOARGS, "Bytes held that no reply returned yet covers."},
    {NULL, NULL, 0, NULL},
};

static PyTypeObject ReplyParserType = {
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name = "motet_resp._parser.ReplyParser",
    .tp_basicsize = sizeof(ReplyParser),
    .tp_flags = Py_TPFLAGS_DEFAULT,
    .tp_doc = "Splits the upstream stream into whole replies: ReplyParser(error_class).",
    .tp_new = PyType_GenericNew,
    .tp_init = (initproc)reply_init,
    .tp_dealloc = (destructor)reply_dealloc,
    .tp_iter = PyObject_SelfIter,
    .tp_iternext = (iternextfunc)reply_next,
    .tp_methods = reply_methods,
};

/* --- CommandParser -------------------------------------------------------- */

typedef struct {
    PyObject_HEAD
    Buffer buf;
    PyObject *error;
} CommandParser;

/* An inline command (words on one line); NULL with no error when the line is not whole. */
static PyObject *
command_inline(CommandParser *self, const char *d, Py_ssize_t n, Py_ssize_t *used)
{
    Py_ssize_t line_end;
    int found = find_line(self->error, d, 0, n, &line_end);
    if (found != FOUND) {
        return NULL;
    }
    PyObject *words = PyList_New(0);
    if (words == NULL) {
        return NULL;
    }
    Py_ssize_t i = 0;
    while (i < line_end) {
        if (d[i] == ' ') {
            i++;
            continue;
        }
        Py_ssize_t j = i;
        while (j < line_end && d[j] != ' ') {
            j++;
        }
        PyObject *word = PyBytes_FromStringAndSize(d + i, j - i);
        if (word == NULL || PyList_Append(words, word) < 0) {
            Py_XDECREF(word);
            Py_DECREF(words);
            return NULL;
        }
        Py_DECREF(word);
        i = j;
    }
    *used = line_end + 2;
    return words;
}

/* A multibulk command; NULL with no error when it is not whole. */
static PyObject *
command_multibulk(CommandParser *self, const char *d, Py_ssize_t n, Py_ssize_t *used)
{
    PyObject *error = self->error;
    Py_ssize_t line_end;
    int found = find_line(error, d, 1, n, &line_end);
    if (found != FOUND) {
        return NULL;
    }
    long long count;
    if (read_length(error, d + 1, line_end - 1, &count) < 0) {
        return NULL;
    }
    const Py_ssize_t first = line_end + 2;
    if (count <= 0) {
        *used = first;
        return PyList_New(0);
    }
    if (count > MAX_AGGREGATE_ITEMS) {
        PyErr_SetString(error, "too many arguments");
        return NULL;
    }
    /* Check that every argument is here before making any of them. */
    Py_ssize_t pos = first;
    for (long long k = 0; k < count; k++) {
        if (pos >= n) {
            return NULL;
        }
        if (d[pos] != '$') {
            PyErr_SetString(error, "command arguments must be bulk strings");
            return NULL;
        }
        found = find_line(error, d, pos + 1, n, &line_end);
        if (found != FOUND) {
            return NULL;
        }
        long long size;
        if (read_length(error, d + pos + 1, line_end - pos - 1, &size) < 0) {
            return NULL;
        }
        if (size < 0 || size > MAX_BULK_BYTES) {
            PyErr_SetString(error, "bad argument length");
            return NULL;
        }
        Py_ssize_t stop = line_end + 2 + (Py_ssize_t)size;
        if (stop + 2 > n) {
            return NULL;
        }
        pos = stop + 2;
    }
    PyObject *args = PyList_New((Py_ssize_t)count);
    if (args == NULL) {
        return NULL;
    }
    pos = first;
    for (Py_ssize_t k = 0; k < (Py_ssize_t)count; k++) {
        const char *cr = memchr(d + pos + 1, '\r', (size_t)(n - pos - 1));
        while (cr[1] != '\n') {  /* the line was found above, so this stops inside it */
            cr = memchr(cr + 1, '\r', (size_t)(d + n - cr - 1));
        }
        long long size;
        read_int(d + pos + 1, cr - (d + pos + 1), &size);
        Py_ssize_t at = (cr - d) + 2;
        PyObject *arg = PyBytes_FromStringAndSize(d + at, (Py_ssize_t)size);
        if (arg == NULL) {
            Py_DECREF(args);
            return NULL;
        }
        PyList_SET_ITEM(args, k, arg);
        pos = at + (Py_ssize_t)size + 2;
    }
    *used = pos;
    return args;
}

static PyObject *
command_next(CommandParser *self)
{
    Buffer *b = &self->buf;
    for (;;) {
        if (b->start == b->end) {
            return NULL;
        }
        const char *d = b->data + b->start;
        const Py_ssize_t n = b->end - b->start;
        Py_ssize_t used = 0;
        PyObject *args = d[0] == '*' ? command_multibulk(self, d, n, &used) : command_inline(self, d, n, &used);
        if (args == NULL) {
            return NULL;
        }
        buffer_consume(b, used);
        if (PyList_GET_SIZE(args) > 0) {
            return args;
        }
        Py_DECREF(args);
    }
}

static PyObject *
command_feed(CommandParser *self, PyObject *data)
{
    if (buffer_feed_object(&self->buf, data) < 0) {
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject *
command_pending(CommandParser *self, PyObject *Py_UNUSED(ignored))
{
    return PyLong_FromSsize_t(self->buf.end - self->buf.start);
}

static int
command_init(CommandParser *self, PyObject *args, PyObject *kwds)
{
    PyObject *error;
    static char *kwlist[] = {"error", NULL};
    if (!PyArg_ParseTupleAndKeywords(args, kwds, "O:CommandParser", kwlist, &error)) {
        return -1;
    }
    if (!PyExceptionClass_Check(error)) {
        PyErr_SetString(PyExc_TypeError, "error must be an exception class");
        return -1;
    }
    Py_XSETREF(self->error, Py_NewRef(error));
    return 0;
}

static void
command_dealloc(CommandParser *self)
{
    buffer_free(&self->buf);
    Py_XDECREF(self->error);
    Py_TYPE(self)->tp_free((PyObject *)self);
}

static PyMethodDef command_methods[] = {
    {"feed", (PyCFunction)command_feed, METH_O, "Add bytes read from the client."},
    {"commands", (PyCFunction)self_iter, METH_NOARGS,
     "Iterate the whole commands held, each a list of byte-string arguments."},
    {"pending", (PyCFunction)command_pending, METH_NOARGS, "Bytes held that no command returned yet covers."},
    {NULL, NULL, 0, NULL},
};

static PyTypeObject CommandParserType = {
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name = "motet_resp._parser.CommandParser",
    .tp_basicsize = sizeof(CommandParser),
    .tp_flags = Py_TPFLAGS_DEFAULT,
    .tp_doc = "Splits the client stream into commands: CommandParser(error_class).",
    .tp_new = PyType_GenericNew,
    .tp_init = (initproc)command_init,
    .tp_dealloc = (destructor)command_dealloc,
    .tp_iter = PyObject_SelfIter,
    .tp_iternext = (iternextfunc)command_next,
    .tp_methods = command_methods,
};

/* --- module --------------------------------------------------------------- */

static int
parser_exec(PyObject *module)
{
    if (PyType_Ready(&ReplyParserType) < 0 || PyType_Ready(&CommandParserType) < 0) {
        return -1;
    }
    if (PyModule_AddObjectRef(module, "ReplyParser", (PyObject *)&ReplyParserType) < 0
        || PyModule_AddObjectRef(module, "CommandParser", (PyObject *)&CommandParserType) < 0
        || PyModule_AddIntConstant(module, "MAX_BULK_BYTES", (long)MAX_BULK_BYTES) < 0
        || PyModule_AddIntConstant(module, "MAX_AGGREGATE_ITEMS", (long)MAX_AGGREGATE_ITEMS) < 0) {
        return -1;
    }
    return 0;
}

static PyModuleDef_Slot parser_slots[] = {
    {Py_mod_exec, parser_exec},
    {Py_mod_multiple_interpreters, Py_MOD_MULTIPLE_INTERPRETERS_NOT_SUPPORTED},
    {Py_mod_gil, Py_MOD_GIL_USED},
    {0, NULL},
};

static struct PyModuleDef parser_module = {
    PyModuleDef_HEAD_INIT,
    .m_name = "motet_resp._parser",
    .m_doc = "The Valkey gateway's RESP framers, compiled.",
    .m_size = 0,
    .m_slots = parser_slots,
};

PyMODINIT_FUNC
PyInit__parser(void)
{
    return PyModuleDef_Init(&parser_module);
}
