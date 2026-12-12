"""Draft a missing `package.yaml` and test questions from what the package already contains.

Nothing here runs package code: scripts are read with `ast`, documents as text.
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from kernel.catalog.manifest import CONTRACT
from kernel.catalog.upload import OUTPUT_DATA_DIRS, skills_root

IMPORT_TO_PIP = {
    "yaml": "pyyaml", "PIL": "pillow", "sklearn": "scikit-learn", "bs4": "beautifulsoup4",
    "dateutil": "python-dateutil", "dotenv": "python-dotenv",
}
# pandas methods that need an optional dependency the image may not have.
PANDAS_OPTIONAL = {"to_markdown": "tabulate", "read_excel": "openpyxl", "to_excel": "openpyxl"}
QUESTION_START = ("what", "why", "how", "which", "who", "when", "where", "show", "list", "compare",
                  "break", "extract", "rank", "give", "find")
MAX_QUESTION_LENGTH = 160


@dataclass
class Draft:
    manifest: dict[str, object]
    questions: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def draft_package(package_dir: Path, offered_inputs: list[str], default_name: str, owner: str) -> Draft:
    notes: list[str] = []
    inputs = draft_inputs(offered_inputs)
    commands = _draft_commands(package_dir, offered_inputs, inputs, notes)
    manifest: dict[str, object] = {
        "name": slugify(default_name) or "package",
        "version": 1,
        "contract": CONTRACT,
        "owner": owner,
        "use_when": _use_when(package_dir) or "Describe in one line when Bob should use this package.",
        "writes": "none",
        "python": _python_dependencies(package_dir, set(_local_modules(package_dir))),
        "inputs": [{"name": name, "description": description} for name, description in inputs.values()],
        "commands": commands,
    }
    return Draft(manifest=manifest, questions=_questions(package_dir), notes=notes)


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    if slug and not slug[0].isalpha():
        slug = f"p-{slug}"
    return slug[:40]


def read_frontmatter(path: Path) -> dict[str, str]:
    text = path.read_text(errors="replace")
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end < 0:
        return {}
    fields: dict[str, str] = {}
    for line in text[3:end].splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip() and not line.startswith((" ", "\t")):
            fields[key.strip()] = value.strip().strip("'\"")
    return fields


def _use_when(package_dir: Path) -> str:
    for skill in sorted(skills_root(package_dir).glob("*/SKILL.md")):
        description = read_frontmatter(skill).get("description", "")
        if description:
            return description
    readme = package_dir / "README.md"
    if readme.exists():
        for block in readme.read_text(errors="replace").split("\n\n"):
            line = " ".join(block.split())
            if line and not line.startswith(("#", "```", "-", "|")):
                return line
    return ""


def draft_inputs(offered: list[str]) -> dict[str, tuple[str, str]]:
    """Map each offered file to an input name: its folder when alone there, otherwise its file name."""
    by_folder: dict[str, list[str]] = {}
    for path in offered:
        by_folder.setdefault(str(PurePosixPath(path).parent), []).append(path)
    inputs: dict[str, tuple[str, str]] = {}
    for folder, files in sorted(by_folder.items()):
        for path in sorted(files):
            base = folder if len(files) == 1 and folder != "." else PurePosixPath(path).stem
            name = slugify(base) or "input"
            while name in {value[0] for value in inputs.values()}:
                name = f"{name}-2"
            inputs[path] = (name, f"{PurePosixPath(path).name} (uploaded with the package)")
    return inputs


def _draft_commands(package_dir: Path, offered: list[str], inputs: dict[str, tuple[str, str]],
                    notes: list[str]) -> dict[str, str]:
    commands: dict[str, str] = {}
    for script in sorted((package_dir / "tools").glob("*.py")):
        tree = _parse(script, notes)
        if tree is None or not _has_main_guard(tree):
            continue
        relative = script.relative_to(package_dir).as_posix()
        arguments: list[str] = []
        skip = False
        for flag, default in _path_arguments(tree):
            mapped = _map_default(default, offered, inputs)
            if mapped == "wiki":
                notes.append(f"{relative} keeps its own wiki; it is left out because Bob saves analyses itself")
                skip = True
                break
            if mapped:
                arguments.append(f"{flag} {mapped}")
            elif default.startswith("data/"):
                notes.append(f"{relative}: {flag} defaults to {default}, which was not uploaded; "
                             "add it as an input or fix the command")
        if not skip:
            commands[slugify(script.stem)] = " ".join([f"python {relative}", *arguments])
    # Commands that read uploaded inputs usually prepare data for the others, so list them first.
    return dict(sorted(commands.items(), key=lambda item: ("{inputs." not in item[1], item[0])))


def _parse(script: Path, notes: list[str]) -> ast.Module | None:
    try:
        return ast.parse(script.read_text(errors="replace"))
    except SyntaxError as exc:
        notes.append(f"{script.name} could not be read as Python: {exc.msg}")
        return None


def _has_main_guard(tree: ast.Module) -> bool:
    for node in tree.body:
        if isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
            names = [n.id for n in ast.walk(node.test) if isinstance(n, ast.Name)]
            values = [n.value for n in ast.walk(node.test) if isinstance(n, ast.Constant)]
            if "__name__" in names and "__main__" in values:
                return True
    return False


def _path_arguments(tree: ast.Module) -> list[tuple[str, str]]:
    """(flag, default path) for every `add_argument` whose default is a literal path or path constant."""
    constants = _string_constants(tree)
    found: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_argument" and node.args):
            continue
        flag = node.args[0].value if isinstance(node.args[0], ast.Constant) else None
        default = next((kw.value for kw in node.keywords if kw.arg == "default"), None)
        value = _literal_path(default, constants) if default is not None else None
        if isinstance(flag, str) and flag.startswith("--") and value:
            found.append((flag, value))
    return found


def _string_constants(tree: ast.Module) -> dict[str, str]:
    constants: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            value = _literal_path(node.value, {})
            if value:
                constants[node.targets[0].id] = value
    return constants


def _literal_path(node: ast.AST, constants: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Path"
            and len(node.args) == 1 and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)):
        return node.args[0].value
    return None


def _map_default(default: str, offered: list[str], inputs: dict[str, tuple[str, str]]) -> str | None:
    path = PurePosixPath(default)
    if path.parts and path.parts[0] == "wiki":
        return "wiki"
    if len(path.parts) < 2 or path.parts[0] != "data":
        return None
    inside = PurePosixPath(*path.parts[1:])
    if inside.parts[0].lower() in OUTPUT_DATA_DIRS:
        return "{data}/" + inside.as_posix()
    exact = next((item for item in offered if item == inside.as_posix()), None)
    if exact:
        return "{inputs.%s}" % inputs[exact][0]
    siblings = [item for item in offered if PurePosixPath(item).parent == inside.parent]
    if len(siblings) == 1:
        return "{inputs.%s}" % inputs[siblings[0]][0]
    return None


def _local_modules(package_dir: Path) -> list[str]:
    return [path.stem for path in package_dir.rglob("*.py")]


def _python_dependencies(package_dir: Path, local: set[str]) -> list[str]:
    needed: set[str] = set()
    for script in package_dir.rglob("*.py"):
        try:
            tree = ast.parse(script.read_text(errors="replace"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                needed.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                needed.add(node.module.split(".")[0])
            elif isinstance(node, ast.Attribute) and node.attr in PANDAS_OPTIONAL:
                needed.add(PANDAS_OPTIONAL[node.attr])
    third_party = {name for name in needed if name not in sys.stdlib_module_names and name not in local}
    return sorted(IMPORT_TO_PIP.get(name, name) for name in third_party)


def _questions(package_dir: Path) -> list[str]:
    questions: list[str] = []
    for document in [package_dir / "README.md", *sorted(skills_root(package_dir).glob("*/SKILL.md"))]:
        if not document.exists():
            continue
        for block in re.findall(r"```text\n(.*?)```", document.read_text(errors="replace"), flags=re.S):
            line = block.strip()
            if "\n" in line or not line or len(line) > MAX_QUESTION_LENGTH:
                continue
            if line.endswith("?") or line.lower().startswith(QUESTION_START):
                if line not in questions:
                    questions.append(line)
    return questions
