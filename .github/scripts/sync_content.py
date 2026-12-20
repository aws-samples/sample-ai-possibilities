#!/usr/bin/env python3
"""Generate the website pages in _demos/, _experiments/ and _snippets/ from the sample sources.

Run from the repository root:

    python .github/scripts/sync_content.py            # write the pages
    python .github/scripts/sync_content.py --check    # validate only, change nothing

Each sample README becomes one page. The page body is the README with its relative
image paths pointed at the published site and its relative links pointed at GitHub,
because the page is not served from the sample's own folder.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[2]
COLLECTIONS = {"demos": "demo", "experiments": "experiment", "snippets": "snippet"}
DESCRIPTION_LIMIT = 300
DIFFICULTIES = ("easy", "medium", "advanced")

_ABSOLUTE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*:|#|/|\{\{)")
_FENCE = re.compile(r"^(```|~~~)")
_SENTENCE_END = re.compile(r"(?<!e\.g)(?<!i\.e)[.!?](?=\s)")
_LIST_ITEM = re.compile(r"^\s*([-*+]|\d+\.)\s")

warnings: list[str] = []


def site_setting(name: str) -> str:
    match = re.search(rf'^{name}:\s*"?([^"\n]+)"?\s*$', (ROOT / "_config.yml").read_text(), re.MULTILINE)
    if not match:
        raise SystemExit(f"{name} is not set in _config.yml")
    return match.group(1).strip()


BASEURL = site_setting("baseurl").rstrip("/")
REPO_URL = f"https://github.com/{site_setting('repository')}"


def outside_code(markdown: str, transform) -> str:
    """Apply `transform` to the text outside fenced code blocks."""
    out, buffer, fence = [], [], None
    for line in markdown.split("\n"):
        marker = _FENCE.match(line.lstrip())
        if fence is None and marker:
            out.append(transform("\n".join(buffer)))
            buffer, fence = [line], marker.group(1)
        elif fence is not None:
            buffer.append(line)
            if marker and marker.group(1) == fence:
                out.append("\n".join(buffer))
                buffer, fence = [], None
        else:
            buffer.append(line)
    out.append("\n".join(buffer) if fence else transform("\n".join(buffer)))
    return "\n".join(out)


def rewrite_paths(markdown: str, folder: Path) -> str:
    """Make relative images and links work from the generated page."""

    def resolve(path: str) -> tuple[str, str] | None:
        target, _, anchor = path.partition("#")
        if not target or _ABSOLUTE.match(target):
            return None
        resolved = os.path.normpath(folder / target)
        if resolved.startswith(".."):
            return None
        if not (ROOT / resolved).exists():
            warnings.append(f"{folder}/README.md refers to {target}, which is not in the repository")
        return resolved, f"#{anchor}" if anchor else ""

    def image(path: str) -> str:
        found = resolve(path)
        return f"{BASEURL}/{quote(found[0])}" if found else path

    def link(path: str) -> str:
        found = resolve(path)
        if not found:
            return path
        kind = "tree" if (ROOT / found[0]).is_dir() else "blob"
        return f"{REPO_URL}/{kind}/main/{quote(found[0])}{found[1]}"

    def transform(text: str) -> str:
        text = re.sub(r"(!\[[^\]]*\]\()([^)\s]+)", lambda m: m.group(1) + image(m.group(2)), text)
        text = re.sub(r"(<img\b[^>]*?\bsrc=[\"'])([^\"']+)", lambda m: m.group(1) + image(m.group(2)), text)
        text = re.sub(r"(?<!!)(\[[^\]]*\]\()([^)\s]+)", lambda m: m.group(1) + link(m.group(2)), text)
        return re.sub(r"(<a\b[^>]*?\bhref=[\"'])([^\"']+)", lambda m: m.group(1) + link(m.group(2)), text)

    return outside_code(markdown, transform)


def plain(markdown: str) -> str:
    """Markdown or HTML as one line of plain text."""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", markdown)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[*`]{1,3}|(?<!\w)_{1,3}|_{1,3}(?!\w)", "", text)
    text = re.sub(r"^\s*(#+|>|[-*+]|\d+\.)\s+", "", text, flags=re.MULTILINE)
    return re.sub(r"\s+", " ", text).strip()


def shorten(text: str) -> str:
    ends = [m.end() for m in _SENTENCE_END.finditer(text[:DESCRIPTION_LIMIT])]
    if text.endswith(":") and ends:
        # "It does the following:" introduces a list that is not part of the summary.
        return text[: ends[-1]]
    if len(text) <= DESCRIPTION_LIMIT:
        return text
    if ends and ends[-1] > DESCRIPTION_LIMIT // 2:
        return text[: ends[-1]]
    return text[:DESCRIPTION_LIMIT].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def section(markdown: str, heading: str) -> str:
    """The text under a `## heading`, up to the next heading."""
    match = re.search(rf"^##\s+{re.escape(heading)}\s*$(.*?)(?=^#{{1,2}}\s|\Z)", markdown, re.MULTILINE | re.DOTALL)
    return match.group(1) if match else ""


def describe(markdown: str, fallback: str) -> str:
    """A one-paragraph summary: the first prose paragraph of the Overview, or after the title."""
    intro = re.search(r"^#\s+.+?$(.*?)(?=^#{1,6}\s|\Z)", markdown, re.MULTILINE | re.DOTALL)
    for block in (section(markdown, "Overview"), intro.group(1) if intro else ""):
        prose = re.sub(r"^(```|~~~).*?^\1\s*$", "", block, flags=re.MULTILINE | re.DOTALL)
        for paragraph in re.split(r"\n\s*\n", prose):
            first = paragraph.strip()
            if not first or first.startswith(("```", "~~~", "|", "<", "![", "[!", "-", "*", "+", ">")):
                continue
            lines = paragraph.strip().split("\n")
            stop = next((i for i, line in enumerate(lines) if _LIST_ITEM.match(line)), len(lines))
            text = plain("\n".join(lines[:stop]))
            if len(text) >= 30:
                return shorten(text)
    return fallback


def bullet_list(markdown: str, heading: str) -> list[str]:
    items = re.findall(r"^\s*[-*+]\s+(.+)$", section(markdown, heading), re.MULTILINE)
    return [text for text in map(plain, items) if text and not text.startswith("[")]


def difficulty(markdown: str) -> str:
    words = plain(section(markdown, "Difficulty")).lower().split()
    return words[0] if words and words[0] in DIFFICULTIES else "medium"


def first_commit_date(path: Path, existing: Path) -> str:
    """When the source was first added. Stable across runs, so pages are not re-dated."""
    result = subprocess.run(
        ["git", "log", "--diff-filter=A", "--follow", "--format=%as", "--", str(path)],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )  # fmt: skip
    dates = result.stdout.split()
    if dates:
        return dates[-1]
    previous = re.search(r"^date: (\d{4}-\d{2}-\d{2})$", existing.read_text(), re.MULTILINE) if existing.exists() else None
    return previous.group(1) if previous else date.today().isoformat()


def render(front: dict, body: str, source_path: str, label: str) -> str:
    """Front matter values are written as JSON, which is always valid YAML."""
    lines = ["---"]
    # No excerpt: Jekyll would cut one out of the raw block below and warn about it on every build.
    for key, value in {**front, "excerpt_separator": ""}.items():
        if isinstance(value, list):
            if value:
                lines += [f"{key}:"] + [f"  - {json.dumps(item, ensure_ascii=False)}" for item in value]
        elif key == "date":
            lines.append(f"{key}: {value}")
        else:
            lines.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
    kind = "blob" if "." in Path(source_path).name else "tree"
    # raw: sample text may contain {{ }} or {% %}, which Jekyll would otherwise try to run.
    body = body.replace("{% endraw %}", "&#123;% endraw %}")
    return "\n".join(
        [
            *lines,
            "---",
            "",
            "{% raw %}",
            body.strip(),
            "{% endraw %}",
            "",
            "<div class='source-links'>",
            f"  <a href='{REPO_URL}/{kind}/main/{quote(source_path)}' class='btn btn-primary'>{label}</a>",
            "</div>",
            "",
        ]
    )


def readme_page(collection: str, folder: Path, out: Path) -> str:
    source = folder / "README.md"
    markdown = (ROOT / source).read_text(encoding="utf-8")
    title = re.search(r"^#\s+(.+?)\s*$", markdown, re.MULTILINE)
    front = {
        "title": plain(title.group(1)) if title else folder.name,
        "date": first_commit_date(source, out),
        "description": describe(markdown, f"{COLLECTIONS[collection].capitalize()} from AI Possibilities Samples"),
        "layout": COLLECTIONS[collection],
        "difficulty": difficulty(markdown),
        "source_folder": str(folder),
        "tags": bullet_list(markdown, "Tags"),
        "technologies": bullet_list(markdown, "Technologies"),
    }
    # The layout prints the title, so the README's own heading would repeat it.
    body = markdown.replace(title.group(0), "", 1) if title else markdown
    return render(front, rewrite_paths(body, folder), str(folder), "View on GitHub")


def code_page(source: Path, out: Path) -> str:
    code = (ROOT / source).read_text(encoding="utf-8")
    docstring = re.search(r'"""(.+?)"""', code, re.DOTALL)
    front = {
        "title": source.stem.replace("-", " ").replace("_", " ").title(),
        "date": first_commit_date(source, out),
        "description": shorten(plain(docstring.group(1).strip().split("\n\n")[0])) if docstring else "Code snippet",
        "layout": "snippet",
        "language": "python",
        "source_file": str(source),
    }
    return render(front, f"```python\n{code.rstrip()}\n```", str(source), "View on GitHub")


def note_page(source: Path, out: Path) -> str:
    markdown = (ROOT / source).read_text(encoding="utf-8")
    front = {
        "title": source.stem.replace("-", " ").replace("_", " ").title(),
        "date": first_commit_date(source, out),
        "description": describe(markdown, "Snippet"),
        "layout": "snippet",
        "source_file": str(source),
    }
    return render(front, rewrite_paths(markdown, source.parent), str(source), "View on GitHub")


def build(out_root: Path) -> dict[Path, str]:
    """Every generated page, keyed by its path under `out_root`."""
    pages: dict[Path, str] = {}
    for collection in COLLECTIONS:
        base = Path(collection)
        if not (ROOT / base).is_dir():
            continue
        target = out_root / f"_{collection}"
        for entry in sorted((ROOT / base).iterdir()):
            relative = base / entry.name
            if entry.is_dir() and (entry / "README.md").exists():
                out = target / f"{entry.name}.md"
                pages[out] = readme_page(collection, relative, ROOT / f"_{collection}" / out.name)
            if collection != "snippets":
                continue
            if entry.is_file() and entry.suffix in (".py", ".md"):
                out = target / f"{entry.stem}.md"
                page = code_page if entry.suffix == ".py" else note_page
                pages[out] = page(relative, ROOT / "_snippets" / out.name)
            elif entry.is_dir():
                for script in sorted(entry.glob("*.py")):
                    if script.name != "__init__.py":
                        out = target / f"{entry.name}-{script.stem}.md"
                        pages[out] = code_page(relative / script.name, ROOT / "_snippets" / out.name)
    return pages


def invalid_front_matter(pages: dict[Path, str]) -> list[str]:
    try:
        import yaml
    except ImportError:
        print("PyYAML is not installed; skipping the front matter check", file=sys.stderr)
        return []
    problems = []
    for path, text in pages.items():
        try:
            front = yaml.safe_load(text.split("---", 2)[1])
            if not front.get("title") or not front.get("description"):
                problems.append(f"{path.name}: title or description is empty")
        except yaml.YAMLError as error:
            problems.append(f"{path.name}: {error}")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--check", action="store_true", help="validate the pages without writing them")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as scratch:
        pages = build(Path(scratch) if args.check else ROOT)
    for message in sorted(set(warnings)):
        print(f"::warning::{message}")
    problems = invalid_front_matter(pages)
    for problem in problems:
        print(f"::error::{problem}")
    if problems:
        return 1
    if args.check:
        print(f"{len(pages)} pages are valid")
        return 0

    for path, text in pages.items():
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8")
    # Pages whose source was removed.
    for collection in COLLECTIONS:
        for stale in set((ROOT / f"_{collection}").glob("*.md")) - set(pages):
            if re.search(r"^source_(folder|file):", stale.read_text(encoding="utf-8"), re.MULTILINE):
                stale.unlink()
                print(f"removed {stale.relative_to(ROOT)}")
    print(f"wrote {len(pages)} pages")
    return 0


if __name__ == "__main__":
    sys.exit(main())
