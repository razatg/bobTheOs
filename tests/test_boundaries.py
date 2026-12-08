"""Architecture boundaries (bob-the-os.md §5.1): the kernel knows no package; packages are reached only
through the CLI/facade entry points. Every remaining exception is named here with its reason, so the
lists can only shrink."""

import ast
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# (file, imported module prefix) -> why it is still allowed
KERNEL_IMPORT_EXCEPTIONS = {
    ("kernel/memory/decisions/review.py", "lib.bob.platform.metrics"):
        "decision review recomputes app-campaign metrics until metrics come from package manifests",
}
# Files outside packages/google_ads that may import it: the entry points that register its commands.
GOOGLE_ADS_ENTRY_POINTS = {
    "lib/datapull.py": "compatibility facade for ./bob",
    "lib/bob/cli.py": "registers the package's ./bob commands",
    "lib/bob/mcp/server.py": "MCP analysis tools over Google Ads datasets (moves with the package later)",
    "lib/bob/platform/core.py": "load_profile reads a Google Ads account profile and adds its goal aliases",
    "server/app.py": "mounts the package's web routes and asks it for runtime config and sign-in state",
}
GOOGLE_TERMS = re.compile(r"garf|google|customer_id|in_app_conversions|installs|campaign", re.IGNORECASE)
KERNEL_TERM_EXCEPTIONS = {
    "kernel/memory/decisions/records.py": "decision journal validates app-campaign metrics and entity keys",
    "kernel/memory/decisions/review.py": "decision review recomputes app-campaign metrics",
    "kernel/memory/search.py": "plan search matches plans by the customer_id field they carry",
    "kernel/identity/resources.py": "explains that Google Ads accounts are not yet resources rows",
    "kernel/runtime/workspace.py": "removes other packages' folders (e.g. garf/) from a package workspace",
}


def python_files(folder: str) -> list[Path]:
    return sorted((ROOT / folder).rglob("*.py"))


def imported_modules(path: Path) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.add(node.module)
            modules.update(f"{node.module}.{alias.name}" for alias in node.names)
    return modules


def module_exists(module: str) -> bool:
    base = ROOT.joinpath(*module.split("."))
    return base.with_suffix(".py").is_file() or (base / "__init__.py").is_file() or base.is_dir()


def own_imports(path: Path) -> set[str]:
    """Every module of Bob's own this file imports, lazy ones inside functions included, with relative
    imports resolved against the file's package."""
    package = path.relative_to(ROOT).parent.parts
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom) and node.level:
            base = package[:len(package) - node.level + 1]
            found.add(".".join(base + tuple((node.module or "").split(".") if node.module else ())))
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
        elif isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
    return {m for m in found if m.split(".")[0] in {"kernel", "lib", "server", "packages"}}


class BoundaryTests(unittest.TestCase):
    def test_every_import_of_bobs_own_code_names_a_module_that_exists(self):
        missing = [f"{path.relative_to(ROOT)} imports {module}"
                   for folder in ("kernel", "lib", "server", "packages") for path in python_files(folder)
                   for module in own_imports(path) if not module_exists(module)]
        self.assertEqual(missing, [])

    def test_kernel_imports_no_package_and_no_legacy_code_beyond_named_exceptions(self):
        offenders = []
        for path in python_files("kernel"):
            relative = path.relative_to(ROOT).as_posix()
            for module in imported_modules(path):
                if not module.startswith(("packages", "lib", "server")):
                    continue
                if not any(relative == f and module.startswith(m) for f, m in KERNEL_IMPORT_EXCEPTIONS):
                    offenders.append(f"{relative} imports {module}")
        self.assertEqual(offenders, [])

    def test_google_ads_package_is_reached_only_through_its_entry_points(self):
        offenders = []
        for folder in ("lib", "kernel", "server", "packages"):
            for path in python_files(folder):
                relative = path.relative_to(ROOT).as_posix()
                if relative.startswith("packages/google_ads/") or relative in GOOGLE_ADS_ENTRY_POINTS:
                    continue
                if any(m.startswith("packages.google_ads") for m in imported_modules(path)):
                    offenders.append(relative)
        self.assertEqual(offenders, [])

    def test_kernel_names_no_google_ads_terms_beyond_named_exceptions(self):
        offenders = [path.relative_to(ROOT).as_posix() for path in python_files("kernel")
                     if GOOGLE_TERMS.search(path.read_text())
                     and path.relative_to(ROOT).as_posix() not in KERNEL_TERM_EXCEPTIONS]
        self.assertEqual(offenders, [])

    def test_exceptions_still_apply(self):
        """Remove an exception as soon as it is no longer needed."""
        for relative in KERNEL_TERM_EXCEPTIONS:
            self.assertRegex((ROOT / relative).read_text(), GOOGLE_TERMS, relative)
        for relative in GOOGLE_ADS_ENTRY_POINTS:
            self.assertTrue(any(m.startswith("packages.google_ads") for m in imported_modules(ROOT / relative)), relative)

    def test_creative_studio_and_google_ads_never_import_each_other(self):
        # They meet only through Bob's handoff files (kernel/handoff); Creative Studio runs as a plugin
        # in its own process, so it imports nothing of Bob's either.
        for path in python_files("packages/creative_studio"):
            bob = {m for m in imported_modules(path) if m.split(".")[0] in {"kernel", "lib", "server", "packages"}}
            self.assertEqual(bob, set(), path)
        for path in python_files("packages/google_ads"):
            self.assertFalse(any("creative_studio" in m for m in imported_modules(path)), path)

    def test_google_ads_package_follows_the_contract_layout(self):
        package = ROOT / "packages" / "google_ads"
        for required in ("package.yaml", "skills", "tools", "tests/questions.yaml", "queries"):
            self.assertTrue((package / required).exists(), required)
        self.assertTrue(list((package / "skills").glob("*/SKILL.md")))


if __name__ == "__main__":
    unittest.main()
