"""Run Python source from stdin and report what each line produced, as JSON.

Usage: python runner.py <script path, or ""> <timeout seconds>
       python runner.py <script path, or ""> session

The first form runs the whole source once. The second stays open, keeps the
script's variables between runs, and takes one JSON request per line (see
Session).

The source is rewritten before it runs: the value of each expression,
assignment, return and loop variable is passed through a recorder that hands it
back unchanged. Code the script imports is left alone.
"""

import __future__
import ast
import asyncio
import atexit
import io
import json
import os
import queue
import reprlib
import signal
import sys
import threading
import time
import types

RECORD = "__peekline_record__"
ENTER = "__peekline_enter__"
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
    """Collects results. Places are (chunk, line).

    A chunk is one piece of source that was compiled together. A session runs
    many, and the lines of an older one may have moved in the editor since.
    """

    def __init__(self, filename):
        self.filename = filename
        self.anchors = {}  # place -> last line of its statement
        self.chunks = {}  # id of a code object -> its chunk
        self.codes = []  # keeps those code objects, and so their ids, alive
        self.lock = threading.RLock()
        self.local = threading.local()
        self.repr = Repr()
        self.reset()

    def reset(self):
        self.series = {}  # (chunk, line, column, label) -> Series
        self.pending = {}  # place -> output not yet tied to a finished statement
        self.errors = []
        self.entered = set()  # (chunk, first line, last line) of functions called

    def enter(self, *function):
        if not getattr(self.local, "quiet", False):
            self.entered.add(function)

    def register(self, code, chunk):
        self.codes.append(code)
        self.chunks[id(code)] = chunk
        for const in code.co_consts:
            if isinstance(const, types.CodeType):
                self.register(const, chunk)

    def place(self, code, line):
        chunk = self.chunks.get(id(code), 0)
        return chunk, self.anchors.get((chunk, line), line)

    def add(self, key, text):
        with self.lock:
            self.series.setdefault(key, Series()).add(text)

    def record(self, value, chunk, line, column, label, show_none):
        if getattr(self.local, "quiet", False):
            return value
        self.flush((chunk, line))
        if value is not None or show_none:
            # A user-defined __repr__ may itself be instrumented: don't record it
            self.local.quiet = True
            try:
                text = self.repr.repr(value)
            except Exception:
                text = "<%s>" % type(value).__name__
            finally:
                self.local.quiet = False
            self.add((chunk, line, column, label), one_line(text))
        return value

    def output(self, text):
        if getattr(self.local, "quiet", False):
            return
        frame = sys._getframe(1)
        while frame and frame.f_code.co_filename != self.filename:
            frame = frame.f_back
        if frame:
            place = self.place(frame.f_code, frame.f_lineno)
            with self.lock:
                self.pending.setdefault(place, []).append(text)

    def flush(self, place):
        with self.lock:
            text = "".join(self.pending.pop(place, ())).rstrip("\n")
            if text:
                text = text[: MAX_TEXT + 1].replace("\n", " ⏎ ")
                self.add(place + (1 << 30, "prints "), one_line(text))

    def error(self, exc, tb, chunk=0):
        place = None
        while tb:
            if tb.tb_frame.f_code.co_filename == self.filename:
                place = self.place(tb.tb_frame.f_code, tb.tb_lineno)
            tb = tb.tb_next
        if place is None:
            own = isinstance(exc, SyntaxError) and exc.filename == self.filename
            place = chunk, own and exc.lineno or 1
        try:
            message = exc.msg if isinstance(exc, SyntaxError) else str(exc)
        except Exception:
            message = ""
        name = type(exc).__name__
        self.fail(place, "%s: %s" % (name, message) if message else name)

    def fail(self, place, text):
        with self.lock:
            self.errors.append({"chunk": place[0], "line": place[1], "text": "✗ " + one_line(text), "error": True})

    def results(self):
        with self.lock:
            for place in list(self.pending):
                self.flush(place)
            found = [
                {"chunk": key[0], "line": key[1], "text": "→ " + key[3] + self.series[key].render(), "error": False}
                for key in sorted(self.series)
            ]
            return found + self.errors


class Instrument(ast.NodeTransformer):
    def __init__(self, anchors, chunk=0):
        self.anchors = anchors
        self.chunk = chunk

    def wrap(self, value, stmt, line=None, label="", show_none=True):
        line = line or stmt.end_lineno
        args = [value] + [ast.Constant(a) for a in (self.chunk, line, stmt.col_offset, label, show_none)]
        call = ast.Call(ast.Name(RECORD, ast.Load()), args, [])
        for node in [call, call.func] + args[1:]:
            ast.copy_location(node, stmt)
        return call

    def visit(self, node):
        compound = hasattr(node, "body") or hasattr(node, "cases")
        if isinstance(node, ast.stmt) and not compound:
            for line in range(node.lineno, node.end_lineno + 1):
                # `a = 1; b = [` can put two statements on a line: first wins
                self.anchors.setdefault((self.chunk, line), node.end_lineno)
        return super().visit(node)

    def visit_docstring_owner(self, node):
        has_doc = ast.get_docstring(node, clean=False) is not None
        doc = node.body.pop(0) if has_doc else None
        self.generic_visit(node)
        if doc:
            node.body.insert(0, doc)
        return node

    visit_Module = visit_ClassDef = visit_docstring_owner

    def visit_FunctionDef(self, node):
        documented = ast.get_docstring(node, clean=False) is not None
        self.visit_docstring_owner(node)
        if self.chunk:  # only sessions have results of earlier calls to replace
            args = [ast.Constant(a) for a in (self.chunk, node.lineno, node.end_lineno)]
            enter = ast.Expr(ast.Call(ast.Name(ENTER, ast.Load()), args, []))
            for new in ast.walk(enter):
                if "lineno" in new._attributes:
                    ast.copy_location(new, node)
            node.body.insert(1 if documented else 0, enter)
        return node

    visit_AsyncFunctionDef = visit_FunctionDef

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


def first_line(stmt):
    return min([stmt.lineno] + [d.lineno for d in getattr(stmt, "decorator_list", ())])


def blocks(stmt):
    """The lists of statements directly inside a compound statement."""
    parts = [stmt] + getattr(stmt, "handlers", []) + getattr(stmt, "cases", [])
    found = [getattr(part, name, None) for part in parts for name in ("body", "orelse", "finalbody")]
    return [block for block in found if block]


def pick(body, start, end):
    """The statements of the innermost block that the lines start..end touch."""
    hit = [s for s in body if first_line(s) <= end and s.end_lineno >= start]
    if len(hit) == 1 and start > hit[0].lineno:
        inner = [found for found in (pick(b, start, end) for b in blocks(hit[0])) if found]
        if len(inner) == 1:
            return inner[0]
    return hit


class Session:
    """Runs parts of a script, one request at a time, in one namespace.

    {"id": n, "source": text, "start": line, "end": line, "nested": bool}
        Run the top-level statements on those lines, or with "nested" the
        innermost ones. The first time, everything above them runs as well.
    {"id": n, "call": expression, "line": line}
        Evaluate a call and show its result on that line.

    The id becomes the chunk of the code it runs.
    """

    def __init__(self, recorder, namespace):
        self.recorder = recorder
        self.namespace = namespace
        namespace[ENTER] = recorder.enter
        self.started = False
        self.running = False

    def interrupt(self, *_):
        if self.running:
            raise KeyboardInterrupt

    def handle(self, request):
        self.recorder.reset()
        reply = {"id": request["id"]}
        try:
            self.running = True
            if "call" in request:
                self.call(request)
            else:
                self.run(request, reply)
            self.running = False
        except BaseException as exc:
            self.running = False
            self.failed(exc, request)
        reply["results"] = self.recorder.results()
        reply["entered"] = sorted(self.recorder.entered)
        return reply

    def failed(self, exc, request):
        if isinstance(exc, SystemExit) and exc.code in (None, 0):
            return
        if "call" in request and isinstance(exc, SyntaxError) and exc.filename == "<call>":
            self.recorder.fail((request["id"], request["line"]), "SyntaxError: %s" % exc.msg)
            return
        self.recorder.error(exc, exc.__traceback__, request["id"])
        if isinstance(exc, KeyboardInterrupt):
            self.recorder.errors[-1]["text"] = "✗ Stopped"

    def run(self, request, reply):
        filename, chunk = self.recorder.filename, request["id"]
        tree = ast.parse(request["source"], filename)
        start, end = request["start"], request["end"]
        top = touched = [s for s in tree.body if first_line(s) <= end and s.end_lineno >= start]
        if not top:
            reply["empty"] = True
            return
        if request["nested"]:
            top = pick(tree.body, start, end)
        body = top
        if not self.started:
            body = tree.body[: tree.body.index(touched[0])] + top
        reply["ran"] = [first_line(body[0]), body[-1].end_lineno]
        target = top[0]
        if len(top) == 1 and isinstance(target, (ast.FunctionDef, ast.AsyncFunctionDef)) and not request["nested"]:
            reply["function"] = describe(target)

        flags = 0
        for stmt in tree.body:
            if isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__":
                for name in stmt.names:
                    flags |= getattr(__future__, name.name).compiler_flag
        instrument = Instrument(self.recorder.anchors, chunk)
        module = ast.Module(body, [])
        if body[0] is tree.body[0]:
            instrument.visit(module)
        else:
            instrument.generic_visit(module)  # a leading string is no docstring here
        code = compile(module, filename, "exec", flags, dont_inherit=True)
        self.recorder.register(code, chunk)
        self.started = True
        exec(code, self.namespace)

    def call(self, request):
        place = request["id"], request["line"]
        tree = ast.parse(request["call"].strip(), "<call>", "eval")
        try:
            value = eval(compile(tree, "<call>", "eval", dont_inherit=True), self.namespace)
            if asyncio.iscoroutine(value):
                value = asyncio.run(value)
        except Exception as exc:
            tb = exc.__traceback__
            while tb and tb.tb_frame.f_code.co_filename != self.recorder.filename:
                tb = tb.tb_next
            if tb:
                raise
            self.recorder.fail(place, "%s: %s" % (type(exc).__name__, exc))
            return
        self.recorder.record(value, *place, 0, request["call"].strip() + " = ", True)


def describe(function):
    args = function.args
    positional = getattr(args, "posonlyargs", []) + args.args
    return {
        "name": function.name,
        "line": function.lineno,
        "args": ast.unparse(args) if hasattr(ast, "unparse") else ", ".join(a.arg for a in positional),
        "required": len(positional) > len(args.defaults) or None in args.kw_defaults,
    }


def serve(session, requests, report):
    signal.signal(signal.SIGINT, session.interrupt)
    waiting = queue.Queue()

    def read():
        for line in requests:
            waiting.put(json.loads(line))
        # Neovim closed the session: finish, but don't linger in a long run
        waiting.put(None)
        time.sleep(2)
        os._exit(1)

    threading.Thread(target=read, daemon=True).start()
    while True:
        request = waiting.get()
        if request is None:
            return
        write_all(report, json.dumps(session.handle(request)).encode() + b"\n")


def write_all(fd, data):
    while data:
        data = data[os.write(fd, data):]


def main():
    path, mode = sys.argv[1], sys.argv[2]
    filename = path or "<buffer>"
    session = mode == "session"
    if session:
        requests = os.fdopen(os.dup(0), encoding="utf-8")
    else:
        source, timeout = sys.stdin.buffer.read().decode("utf-8"), float(mode)

    # Keep a private copy of stdout for the report; the script gets none of the
    # real streams, so nothing it or its subprocesses write can corrupt it.
    report = os.dup(1)
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)

    recorder = Recorder(filename)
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

    if session:
        serve(Session(recorder, module.__dict__), requests, report)
    else:
        run_once(source, timeout, recorder, module.__dict__, report)


def run_once(source, timeout, recorder, namespace, report):
    filename = recorder.filename
    pid = os.getpid()
    report_lock = threading.Lock()
    reported = []

    def send():
        with report_lock:
            if reported or os.getpid() != pid:
                return
            reported.append(True)
            write_all(report, json.dumps(recorder.results()).encode())

    main_thread = threading.get_ident()

    def expire():
        frame = sys._current_frames().get(main_thread)
        while frame and frame.f_code.co_filename != filename:
            frame = frame.f_back
        place = recorder.place(frame.f_code, frame.f_lineno) if frame else (0, 1)
        recorder.fail(place, "Stopped: still running after %gs" % timeout)
        send()
        os._exit(1)

    timer = threading.Timer(timeout, expire)
    timer.daemon = True
    timer.start()
    try:
        tree = Instrument(recorder.anchors).visit(ast.parse(source, filename))
        exec(compile(tree, filename, "exec", dont_inherit=True), namespace)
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
