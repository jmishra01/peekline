"""Run Python source from stdin and report what each line produced, as JSON.

Usage: python runner.py <script path, or ""> <timeout seconds>

The source is rewritten before it runs: the value of each expression,
assignment, return and loop variable is passed through a recorder that hands it
back unchanged. Code the script imports is left alone.
"""

import ast
import atexit
import io
import json
import os
import reprlib
import sys
import threading
import types

RECORD = "__peekline_record__"
KEEP = 4  # results kept per statement, besides the latest one
MAX_TEXT = 300


class Repr(reprlib.Repr):
    def __init__(self):
        super().__init__()
        self.maxlist = self.maxtuple = self.maxset = self.maxfrozenset = 20
        self.maxdeque = self.maxarray = self.maxdict = 20
        self.maxstring = self.maxlong = self.maxother = 200

    def repr_dict(self, obj, level):
        # reprlib sorts the keys; keep insertion order instead
        if not obj:
            return "{}"
        if level <= 0:
            return "{...}"
        parts = []
        for i, (key, value) in enumerate(obj.items()):
            if i == self.maxdict:
                parts.append("...")
                break
            parts.append("%s: %s" % (self.repr1(key, level - 1), self.repr1(value, level - 1)))
        return "{%s}" % ", ".join(parts)


def one_line(text):
    if "\n" in text:
        text = " ".join(text.split())
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "…"


class Series:
    """The results of one statement, over every time it ran."""

    def __init__(self):
        self.first, self.last, self.count = [], "", 0

    def add(self, text):
        self.count += 1
        self.last = text
        if len(self.first) < KEEP:
            self.first.append(text)

    def render(self):
        parts = list(self.first)
        if self.count > KEEP + 1:
            parts.append("…")
        if self.count > KEEP:
            parts.append(self.last)
        text = ", ".join(parts)
        return text if self.count == 1 else "%s  (×%d)" % (text, self.count)


class Recorder:
    def __init__(self, filename):
        self.filename = filename
        self.anchors = {}  # source line -> last line of its statement
        self.series = {}  # (line, column, label) -> Series
        self.pending = {}  # line -> output not yet tied to a finished statement
        self.errors = []
        self.lock = threading.RLock()
        self.local = threading.local()
        self.repr = Repr()

    def anchor(self, line):
        return self.anchors.get(line, line)

    def add(self, key, text):
        with self.lock:
            self.series.setdefault(key, Series()).add(text)

    def record(self, value, line, column, label, show_none):
        if getattr(self.local, "quiet", False):
            return value
        self.flush(line)
        if value is not None or show_none:
            # A user-defined __repr__ may itself be instrumented: don't record it
            self.local.quiet = True
            try:
                text = self.repr.repr(value)
            except Exception:
                text = "<%s>" % type(value).__name__
            finally:
                self.local.quiet = False
            self.add((line, column, label), one_line(text))
        return value

    def output(self, text):
        if getattr(self.local, "quiet", False):
            return
        frame = sys._getframe(1)
        while frame and frame.f_code.co_filename != self.filename:
            frame = frame.f_back
        if frame:
            line = self.anchor(frame.f_lineno)
            with self.lock:
                self.pending.setdefault(line, []).append(text)

    def flush(self, line):
        with self.lock:
            text = "".join(self.pending.pop(line, ())).rstrip("\n")
            if text:
                text = text[: MAX_TEXT + 1].replace("\n", " ⏎ ")
                self.add((line, 1 << 30, "prints "), one_line(text))

    def error(self, exc, tb):
        line = None
        while tb:
            if tb.tb_frame.f_code.co_filename == self.filename:
                line = tb.tb_lineno
            tb = tb.tb_next
        if line is None and isinstance(exc, SyntaxError) and exc.filename == self.filename:
            line = exc.lineno
        try:
            message = exc.msg if isinstance(exc, SyntaxError) else str(exc)
        except Exception:
            message = ""
        name = type(exc).__name__
        self.fail(line or 1, "%s: %s" % (name, message) if message else name)

    def fail(self, line, text):
        with self.lock:
            self.errors.append({"line": self.anchor(line), "text": "✗ " + one_line(text), "error": True})

    def results(self):
        with self.lock:
            for line in list(self.pending):
                self.flush(line)
            found = [
                {"line": key[0], "text": "→ " + key[2] + self.series[key].render(), "error": False}
                for key in sorted(self.series)
            ]
            return found + self.errors


class Instrument(ast.NodeTransformer):
    def __init__(self, anchors):
        self.anchors = anchors

    def wrap(self, value, stmt, line=None, label="", show_none=True):
        line = line or stmt.end_lineno
        args = [value] + [ast.Constant(a) for a in (line, stmt.col_offset, label, show_none)]
        call = ast.Call(ast.Name(RECORD, ast.Load()), args, [])
        for node in [call, call.func] + args[1:]:
            ast.copy_location(node, stmt)
        return call

    def visit(self, node):
        compound = hasattr(node, "body") or hasattr(node, "cases")
        if isinstance(node, ast.stmt) and not compound:
            for line in range(node.lineno, node.end_lineno + 1):
                # `a = 1; b = [` can put two statements on a line: first wins
                self.anchors.setdefault(line, node.end_lineno)
        return super().visit(node)

    def visit_docstring_owner(self, node):
        has_doc = ast.get_docstring(node, clean=False) is not None
        doc = node.body.pop(0) if has_doc else None
        self.generic_visit(node)
        if doc:
            node.body.insert(0, doc)
        return node

    visit_Module = visit_ClassDef = visit_docstring_owner
    visit_FunctionDef = visit_AsyncFunctionDef = visit_docstring_owner

    def visit_Expr(self, node):
        if not (isinstance(node.value, ast.Constant) and node.value.value is Ellipsis):
            node.value = self.wrap(node.value, node, show_none=False)
        return node

    def visit_value(self, node):
        if node.value is not None:
            node.value = self.wrap(node.value, node)
        return node

    visit_Assign = visit_AnnAssign = visit_Return = visit_value

    def visit_AugAssign(self, node):
        # Show the updated target, if reading it again cannot run other code
        if not isinstance(node.target, ast.Name):
            return node
        show = ast.Expr(self.wrap(load(node.target), node))
        return [node, ast.copy_location(show, node)]

    def visit_For(self, node):
        self.generic_visit(node)
        names = [node.target] if isinstance(node.target, ast.Name) else getattr(node.target, "elts", [None])
        if all(isinstance(n, ast.Name) for n in names):
            label = ", ".join(n.id for n in names) + " = "
            header = node.iter.end_lineno
            show = ast.Expr(self.wrap(load(node.target), node, header, label))
            node.body.insert(0, ast.copy_location(show, node))
        return node

    visit_AsyncFor = visit_For


def load(target):
    """The same name, or tuple of names, read instead of assigned."""
    if isinstance(target, ast.Name):
        new = ast.Name(target.id, ast.Load())
    else:
        new = ast.Tuple([load(n) for n in target.elts], ast.Load())
    return ast.copy_location(new, target)


class Output(io.BufferedIOBase):
    def __init__(self, recorder, fd):
        self.recorder, self.fd = recorder, fd

    def writable(self):
        return True

    def fileno(self):
        return self.fd

    def write(self, data):
        self.recorder.output(bytes(data).decode("utf-8", "replace"))
        return len(data)


def main():
    path, timeout = sys.argv[1], float(sys.argv[2])
    source = sys.stdin.buffer.read().decode("utf-8")
    filename = path or "<buffer>"

    # Keep a private copy of stdout for the report; the script gets none of the
    # real streams, so nothing it or its subprocesses write can corrupt it.
    report = os.dup(1)
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)

    recorder = Recorder(filename)
    pid = os.getpid()
    report_lock = threading.Lock()
    reported = []

    def send():
        with report_lock:
            if reported or os.getpid() != pid:
                return
            reported.append(True)
            data = json.dumps(recorder.results()).encode()
            while data:
                data = data[os.write(report, data):]

    main_thread = threading.get_ident()

    def expire():
        frame = sys._current_frames().get(main_thread)
        while frame and frame.f_code.co_filename != filename:
            frame = frame.f_back
        recorder.fail(frame.f_lineno if frame else 1, "Stopped: still running after %gs" % timeout)
        send()
        os._exit(1)

    sys.stdin = open(os.devnull)
    for name, fd in (("stdout", 1), ("stderr", 2)):
        stream = io.TextIOWrapper(Output(recorder, fd), "utf-8", "backslashreplace", write_through=True)
        setattr(sys, name, stream)
        setattr(sys, "__%s__" % name, stream)
    threading.excepthook = lambda args: recorder.error(args.exc_value, args.exc_traceback)

    module = types.ModuleType("__main__")
    module.__dict__[RECORD] = recorder.record
    if path:
        module.__file__ = path
    sys.modules["__main__"] = module
    sys.argv = [path]
    sys.path[0] = os.path.dirname(path) if path else os.getcwd()

    timer = threading.Timer(timeout, expire)
    timer.daemon = True
    timer.start()
    try:
        tree = Instrument(recorder.anchors).visit(ast.parse(source, filename))
        exec(compile(tree, filename, "exec", dont_inherit=True), module.__dict__)
    except SystemExit as exc:
        if exc.code not in (None, 0):
            recorder.error(exc, exc.__traceback__)
    except BaseException as exc:
        recorder.error(exc, exc.__traceback__)

    for thread in threading.enumerate():
        if thread is not threading.current_thread() and not thread.daemon:
            thread.join()
    atexit._run_exitfuncs()
    timer.cancel()
    send()


if __name__ == "__main__":
    main()
