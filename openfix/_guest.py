"""Run only inside WASI. The host validates the entire response."""

import importlib
import json
import math
import sys
from pathlib import Path


def check_value(value):
    if type(value) is dict:
        if not all(type(key) is str for key in value):
            raise ValueError
        for item in value.values():
            check_value(item)
    elif type(value) is list:
        for item in value:
            check_value(item)
    elif type(value) is float:
        if not math.isfinite(value):
            raise ValueError
    elif type(value) not in (type(None), str, int, bool):
        raise ValueError


def load_module(name):
    module = importlib.import_module(name)
    base = "/work/" + name.replace(".", "/")
    if module.__file__ not in (base + ".py", base + "/__init__.py"):
        raise ValueError
    return module


def run_tests(paths):
    import unittest

    class Results(unittest.TestResult):
        def startTest(self, test):
            super().startTest(test)
            ids.append(test.id())

        def addSuccess(self, test):
            outcomes.append([test.id(), "passed"])

        def addFailure(self, test, err):
            status = "failed" if err[0] is AssertionError else "error"
            outcomes.append([test.id(), status])

        def addError(self, test, err):
            outcomes.append([test.id(), "error"])

        def addSkip(self, test, reason):
            outcomes.append([test.id(), "skipped"])

        def addSubTest(self, test, subtest, err):
            self.stop()

    ids = []
    outcomes = []
    result = Results()
    loader = unittest.TestLoader()
    for path in paths:
        module = load_module(path[:-3].replace("/", "."))
        suite = loader.loadTestsFromModule(module)
        count = suite.countTestCases()
        if loader.errors or not count:
            raise ValueError
        before = result.testsRun
        suite.run(result)
        if result.shouldStop or result.testsRun != before + count:
            raise ValueError
    if ids != [name for name, _ in outcomes]:
        raise ValueError
    return outcomes


def risky_constructs(body):
    """Collect what a repair may keep but not add. This narrows tampering and cannot prevent it."""
    import ast

    found = set()
    for node in (node for statement in body for node in ast.walk(statement)):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            source = (getattr(node, "module", None), getattr(node, "level", 0))
            found.update(("import", *source, name.name, name.asname) for name in node.names)
        elif isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Load):
            found.add(("assign", ast.unparse(node)))
        for _, value in ast.iter_fields(node):
            for text in value if isinstance(value, list) else [value]:
                if not isinstance(text, str):
                    continue
                if len(text) > 4 and text.startswith("__") and text.endswith("__"):
                    found.add(("dunder", text))
                elif text in {"setattr", "exec", "eval", "globals"}:
                    if not isinstance(node, ast.Constant):
                        found.add(("call", text))
    return found


def inspect_edit(function):
    import ast

    def split(name):
        data = Path("/work", name).read_bytes()
        tree = ast.parse(data)
        matches = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == function]
        if len(matches) != 1:
            return None, set()
        target = matches[0]
        risky = risky_constructs(target.body)
        lines = data.splitlines(keepends=True)
        doc = ast.get_docstring(target, clean=False)
        target.body = []
        outside = (
            ast.dump(tree),
            doc,
            lines[: target.lineno - 1],
            lines[target.end_lineno :],
        )
        return outside, risky

    before, kept = split("original.py")
    after, used = split("candidate.py")
    return before is not None and before == after and used <= kept


def main():
    sys.path.append("/work")
    request = json.loads(Path("/work/_openfix_request.json").read_bytes())
    if "inspect_edit" in request:
        value = inspect_edit(request["inspect_edit"])
    elif "paths" in request:
        value = run_tests(request["paths"])
    else:
        module = load_module(request["module"])
        value = getattr(module, request["function"])(*request["args"])
    check_value(value)
    print(json.dumps({"value": value}, sort_keys=True, separators=(",", ":"), allow_nan=False))


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise RuntimeError from None
