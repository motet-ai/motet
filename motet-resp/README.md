# motet-resp

The Valkey gateway's RESP framers, written in C: the code that runs on every
byte the gateway carries between seats and their organization's Valkey.

| Framer | What it hands back |
|---|---|
| `ReplyParser` | Each whole reply from the upstream, as its original bytes, and whether it is a push (RESP3 `>`). It finds where a reply ends without building its values, nested to any depth, and resumes a reply that arrives in pieces where the last piece ended. |
| `CommandParser` | Each whole command from the client, as a list of byte-string arguments: multibulk arrays and the inline form a person types into `redis-cli`. |

Runtime code does not import this package directly: it makes the framers
through `motet.core.valkey_gateway.resp` (`reply_parser()`,
`command_parser()`), which gives them the gateway's `ProtocolError`.

```python
from motet.core.valkey_gateway import resp

parser = resp.reply_parser()
parser.feed(b"+OK\r\n:1")
assert list(parser.replies()) == [(b"+OK\r\n", False)]
parser.feed(b"\r\n")
assert list(parser.replies()) == [(b":1\r\n", False)]
```

Both framers are their own iterators: iteration stops at the first value that
is not whole yet and goes on after the next `feed`. A peer that breaks the
protocol, or a bulk string over 512 MiB, an aggregate or command over
1,048,576 items, or a line over 64 KiB with no end yet, raises the error class
the framer was made with. Lengths are read as Python's `int()` reads bytes.

## Building

`uv sync` builds it into the project environment (it needs a C compiler:
Xcode's command line tools on a Mac, `gcc` on Linux) and builds it again when
`src/motet_resp/_parser.c` changes. The images that run the gateway or a seat
build its wheel in a stage of their own, with `gcc` and the hash-pinned
`docker/locked/resp-build.txt`, and install only the wheel.

## Tests

`tests/unit/core/valkey_gateway/test_resp_parity.py` feeds the same streams,
cut at random points and broken at random bytes, to these framers and to a
Python reference, and requires the same replies, commands and errors.

## License

Functional Source License, Version 1.1, or a commercial license. See
`LICENSE`.
