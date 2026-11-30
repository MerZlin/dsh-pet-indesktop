from __future__ import annotations

import argparse
import ast
from difflib import SequenceMatcher
from itertools import combinations
from pathlib import Path


SURFACES = (
    ("pet/chat/widgets.py", "ChatWindow"),
    ("pet/chat/legacy_widgets.py", "ChatWindow"),
    ("pet/quick_chat.py", "QuickChatBubble"),
)


def methods(path: Path, class_name: str):
    tree = ast.parse(path.read_bytes(), filename=str(path))
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name)
    return {node.name: node for node in cls.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def body_tokens(method):
    tree = ast.Module(body=method.body, type_ignores=[])
    return [line.strip() for line in ast.dump(tree, indent=2).splitlines()]


def delegated(method):
    if len(method.body) != 1:
        return False
    statement = method.body[0]
    return (isinstance(statement, (ast.Return, ast.Expr)) and isinstance(statement.value, ast.Call)
            and ast.unparse(statement.value.func).startswith(("self._controller.", "self._delete_sessions")))


def report(root: Path, minimum: float = 0.0):
    scanned = [(path, cls, methods(root / path, cls)) for path, cls in SURFACES if (root / path).is_file()]
    for (left_path, left_cls, left), (right_path, right_cls, right) in combinations(scanned, 2):
        common = left.keys() & right.keys()
        yield f"## `{left_path}:{left_cls}` × `{right_path}:{right_cls}`"
        yield ""
        yield f"Direct method counts: {len(left)} / {len(right)}; same names: {len(common)}."
        yield ""
        yield "| Method | Left line | Right line | AST similarity | Controller delegates |"
        yield "| --- | ---: | ---: | ---: | --- |"
        for name in sorted(common, key=lambda name: left[name].lineno):
            a, b = left[name], right[name]
            similarity = SequenceMatcher(None, body_tokens(a), body_tokens(b), autojunk=False).ratio()
            if similarity >= minimum:
                delegates = "yes" if delegated(a) and delegated(b) else "no"
                yield f"| `{name}` | {a.lineno} | {b.lineno} | {similarity:.3f} | {delegates} |"
        yield ""


def main():
    parser = argparse.ArgumentParser(description="Compare direct method bodies across chat surfaces (no imports).")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--minimum", type=float, default=0.0)
    args = parser.parse_args()
    if not 0 <= args.minimum <= 1:
        parser.error("--minimum must be between 0 and 1")
    missing = [path for path, _ in SURFACES[:2] if not (args.root / path).is_file()]
    if missing:
        parser.error(f"--root missing {' and '.join(missing)}")
    print("\n".join(report(args.root, args.minimum)))


if __name__ == "__main__":
    main()
