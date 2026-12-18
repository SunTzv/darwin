from __future__ import annotations

import ast

ALLOWED_IMPORTS = frozenset(
    {
        "discord",
        "discord.ext",
        "asyncio",
        "random",
        "math",
        "re",
        "json",
        "datetime",
        "time",
        "typing",
        "collections",
        "itertools",
        "functools",
        "textwrap",
        "string",
        "enum",
        "dataclasses",
        "httpx",
        "urllib.parse",
    }
)

BLOCKED_NAMES = frozenset(
    {
        "open",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
        "eval",
        "exec",
        "compile",
        "__import__",
        "os",
    }
)

ALLOWED_DUNDERS = frozenset({"__init__", "__name__", "__class__"})


def _is_allowed_module(name: str) -> bool:
    if name in ALLOWED_IMPORTS:
        return True
    return any(name.startswith(prefix + ".") for prefix in ALLOWED_IMPORTS)


def lint_cog_code(code: str) -> tuple[bool, str]:
    """Best-effort allowlist AST lint for evolved cogs. Reduces accidents; not a sandbox."""
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return False, f"Syntax error on line {exc.lineno}: {exc.msg}"

    has_setup = any(
        isinstance(node, ast.AsyncFunctionDef) and node.name == "setup"
        for node in tree.body
    )
    if not has_setup:
        return False, "Missing top-level `async def setup(bot)` function."

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not _is_allowed_module(alias.name):
                    return False, f"Disallowed import: `{alias.name}`"
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0 or not node.module:
                return False, "Disallowed relative import."
            if not _is_allowed_module(node.module):
                return False, f"Disallowed import: `{node.module}`"
            for alias in node.names:
                if alias.name == "*":
                    return False, f"Wildcard import disallowed: `from {node.module} import *`"
                if (node.module == "asyncio" or node.module.startswith("asyncio.")) and alias.name.startswith(
                    "create_subprocess"
                ):
                    return False, f"Disallowed import: `{node.module}.{alias.name}`"
        elif isinstance(node, ast.Name):
            if node.id in BLOCKED_NAMES:
                return False, f"Disallowed name: `{node.id}`"
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__") and node.attr.endswith("__"):
                if node.attr not in ALLOWED_DUNDERS:
                    return False, f"Disallowed dunder attribute: `{node.attr}`"
            if node.attr.startswith("create_subprocess"):
                return False, f"Disallowed call: `.{node.attr}`"
            if isinstance(node.value, ast.Name) and node.value.id == "os":
                return False, f"Disallowed `os` access: `os.{node.attr}`"

    return True, ""
