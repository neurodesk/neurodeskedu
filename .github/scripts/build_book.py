#!/usr/bin/env python3
"""Build the MyST site from saved outputs without modifying source notebooks."""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
import html
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from urllib.parse import quote, unquote, urlencode, urlsplit

import yaml

from notebook_metadata import extract_authors_from_content


def discover(book: Path) -> tuple[list[Path], list[dict]]:
    pages = sorted(
        p.relative_to(book) for p in book.rglob("*")
        if p.suffix in {".md", ".ipynb"}
        and not any(part.startswith(("_", ".")) for part in p.relative_to(book).parts)
    )
    if Path("intro.md") not in pages:
        raise ValueError("The book needs an intro.md landing page")
    stems = [p.with_suffix("").as_posix() for p in pages]
    if len(stems) != len(set(stems)):
        raise ValueError("Markdown and notebook pages cannot share a source stem")

    def entries(folder: Path) -> list[dict]:
        direct = [p for p in pages if p.parent == folder and p.name != "intro.md"]
        order = ["examples", "tutorials", "review"] if folder == Path("contribute") else []
        direct.sort(key=lambda p: (order.index(p.stem) if p.stem in order else len(order), p))
        nodes = [{"file": p.as_posix()} for p in direct]
        dirs = {folder / p.relative_to(folder).parts[0] for p in pages
                if p.is_relative_to(folder) and len(p.relative_to(folder).parts) > 1}
        preferred = ["examples", "tutorials", "contribute"] if folder == Path(".") else []
        for directory in sorted(dirs, key=lambda p: (
            preferred.index(p.name) if p.name in preferred else len(preferred), p
        )):
            intro = directory / "intro.md"
            if intro not in pages:
                raise ValueError(f"Missing section landing page: {intro}")
            node = {"file": intro.as_posix()}
            children = entries(directory)
            if children:
                node["children"] = children
            nodes.append(node)
        return nodes

    return pages, [{"file": "intro.md"}, *entries(Path("."))]


def frontmatter(text: str) -> tuple[dict, str]:
    match = re.match(r"\A---\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", text, re.S)
    if not match:
        return {}, text
    return yaml.safe_load(match[1]) or {}, text[match.end():]


def link(label: str, url: str) -> str:
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise ValueError(f"Refusing URL with control characters: {url!r}")
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Refusing non-HTTP(S) URL: {url!r}")
    label = re.sub(r"([\\`*_{}\[\]<>])", r"\\\1", label.replace("\n", " "))
    return f"[{label}](<{quote(url, safe=':/?#=&%+@,;~')}>)"


def heading_id(text: str) -> str:
    text = re.sub(r"['‘’\"“”]+", "", text.strip().lower())
    text = re.sub(r"[^a-z0-9-]", "-", text)
    text = re.sub(r"^([0-9-])", r"id-\1", text)
    return re.sub(r"-+", "-", text).strip("-")


def adapt_markdown(text: str, headings: set[str]) -> str:
    # Empty headings create blank entries in the outline. Preserve examples inside code fences.
    lines = []
    fence = None
    for line in text.splitlines(keepends=True):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if marker:
            if fence is None:
                fence = marker[1]
            elif marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = None
        if fence is None and re.fullmatch(r" {0,3}#{1,6}[ \t]*\n?", line):
            continue
        lines.append(line)
    text = "".join(lines)
    text = re.sub(r"(?im)(\b(?:github|twitter):\s*\[?)@([\w-]+)", r"\1\\@\2", text)
    text = re.sub(r"\(@([\w-]+)\)", r"(\\@\1)", text)

    def target(match: re.Match) -> str:
        normalized = heading_id(unquote(match[1]))
        return f"](#{normalized})" if normalized in headings else match[0]

    return re.sub(r"\]\(#([^\s)]+)\)", target, text)


# GitHub Pages rejects files of 100 MB or more, so widget state is split into parts.
WIDGET_PART_SIZE = 50 * 1024**2
# Widget JavaScript (about 5 MB for each NiiVue viewer) is stored once per site and fetched by reference.
ESM_REFERENCE = "nd-esm:"
# Pinned CDN assets with Subresource Integrity (refresh hashes when bumping versions).
REQUIRE_JS_URL = "https://cdnjs.cloudflare.com/ajax/libs/require.js/2.3.8/require.min.js"
REQUIRE_JS_SRI = "sha384-A7Z5VMBqL+ZCqxueQhyLfuw9S6OyjVKC4SnouCwcOioYLcN1ukn0hxcsG4AuSrx/"
HTML_MANAGER_URL = "https://cdn.jsdelivr.net/npm/@jupyter-widgets/html-manager@1.0.15/dist/embed-amd.js"
HTML_MANAGER_SRI = "sha384-/x/n24gdFNkRW3aFeWPOJ5tgVI0ZmBOBu6UKswtJLAm6SIAzWBZUdrLEr5A9yXvL"


def embed_widgets(notebook: dict, stage: Path, source: Path, base_url: str) -> None:
    mime = "application/vnd.jupyter.widget-view+json"
    outputs = [output for cell in notebook["cells"] for output in cell.get("outputs", [])
               if mime in output.get("data", {})]
    if not outputs or "widgets" not in notebook["metadata"]:
        return
    state = notebook["metadata"]["widgets"]["application/vnd.jupyter.widget-state+json"]
    models = state["state"]
    folder = stage / "_static/widgets"
    folder.mkdir(parents=True, exist_ok=True)
    for output in outputs:
        view = output["data"][mime]
        selected = {}
        pending = [view["model_id"]]
        while pending:
            model_id = pending.pop()
            if model_id in selected:
                continue
            if model_id not in models:
                selected = None
                break
            selected[model_id] = models[model_id]
            pending.extend(re.findall(r'"IPY_MODEL_([^"\\]+)"', json.dumps(models[model_id])))
        if selected is None:
            del output["data"][mime]
            continue
        stem = hashlib.sha256(f"{source}:{view['model_id']}".encode()).hexdigest()[:24]
        filename = stem + ".html"
        for model_id, model in selected.items():
            esm = model.get("state", {}).get("_esm")
            if isinstance(esm, str) and len(esm) >= 1000:
                name = "esm-" + hashlib.sha256(esm.encode()).hexdigest()[:24] + ".js"
                (folder / name).write_text(esm)
                selected[model_id] = {**model, "state": {**model["state"], "_esm": ESM_REFERENCE + name}}
        widget_state = json.dumps({**state, "state": selected})
        parts = []
        for start in range(0, len(widget_state), WIDGET_PART_SIZE):
            parts.append(f"{stem}.{len(parts)}.txt")
            (folder / parts[-1]).write_text(widget_state[start:start + WIDGET_PART_SIZE])
        widget_view = json.dumps(view).replace("<", "\\u003c")
        (folder / filename).write_text(
            '<!doctype html><html><head><meta charset="utf-8"><title>Interactive notebook output</title>'
            '<style>body{margin:0}.jupyter-widgets{max-width:100%}</style></head><body>'
            # Refuse unsandboxed top-level navigation: widget HTML must only run inside its opaque sandbox iframe.
            '<script>if (self.origin !== "null") {'
            'document.body.textContent = "This interactive output must be viewed inside its NeurodeskEDU page.";'
            'throw new Error("Refused unsandboxed direct navigation");}</script>'
            # Fit the iframe to the rendered widget via postMessage (frameElement is null under sandbox).
            '<script>new ResizeObserver(() => {const height = document.body.offsetHeight;'
            f'if (height && window.parent !== window) window.parent.postMessage({{type: "nd-widget-height", id: {json.dumps(stem)}, height}}, "*");'
            '}).observe(document.body);</script>'
            f'<script src="{REQUIRE_JS_URL}" integrity="{REQUIRE_JS_SRI}" crossorigin="anonymous"></script>'
            f'<script type="{mime}">{widget_view}</script>'
            '<script>const load = path => fetch(path).then(response => {'
            'if (!response.ok) throw new Error(path + ": " + response.status); return response.text();});'
            'Promise.all(' + json.dumps(parts) + '.map(load)).then(async texts => {'
            'const data = JSON.parse(texts.join(""));'
            'await Promise.all(Object.values(data.state).map(async model => {const esm = model.state?._esm;'
            f'if (typeof esm === "string" && esm.startsWith("{ESM_REFERENCE}")) '
            f'model.state._esm = await load(esm.slice({len(ESM_REFERENCE)}));}}));'
            'const state = document.createElement("script");'
            'state.type = "application/vnd.jupyter.widget-state+json"; state.textContent = JSON.stringify(data);'
            'document.body.append(state); const embed = document.createElement("script");'
            f'embed.src = "{HTML_MANAGER_URL}"; embed.integrity = "{HTML_MANAGER_SRI}"; embed.crossOrigin = "anonymous";'
            'document.body.append(embed);}).catch(error => {document.body.textContent = '
            '"This interactive output could not be loaded (" + error.message + ").";});</script></body></html>'
        )
        output["data"] = {"text/html": (
            f'<iframe src="{html.escape(base_url, quote=True)}/_static/widgets/{filename}" '
            f'data-nd-widget="{stem}" sandbox="allow-scripts" credentialless '
            'title="Interactive notebook output" width="100%" height="620" loading="lazy"></iframe>'
        )}
    del notebook["metadata"]["widgets"]


# Pages whose code cells run in the reader's browser (interactive.yml). The runtime in
# _static/neurodesk boots Linux in WebAssembly and runs the cells in Neurodesk containers
# from CVMFS; MyST's Thebe loads it as its in-browser ("lite") kernel.
INTERACTIVE = "interactive.yml"
RUNTIME = Path("_static/neurodesk")
SW_ROUTES_PLACEHOLDER = "/*__NEURODESK_ROUTES__*/ null"
PYTHON_GLOB_PATTERN = re.compile(r"^[A-Za-z0-9._/*-]+$")
RUNTIME_REQUIRED_FILES = (
    "thebe-lite.min.js",
    "neurodesk-sw.js",
    "edu.js",
    "page.js",
    "licenses/THIRD_PARTY_LICENSES.md",
)


def _validate_relative_site_path(book: Path, target: str, context: str) -> None:
    parsed = urlsplit(target)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return
    if parsed.scheme or target.startswith("//"):
        raise ValueError(f"{INTERACTIVE}: {context} uses unsupported URL scheme: {target!r}")
    if target.startswith("/"):
        raise ValueError(f"{INTERACTIVE}: {context} must be relative to site root without leading '/': {target!r}")
    parts = Path(target).parts
    if not parts or ".." in parts:
        raise ValueError(f"{INTERACTIVE}: {context} uses unsafe relative path: {target!r}")
    if parts[0] != "_static":
        raise ValueError(
            f"{INTERACTIVE}: {context} must live under '_static/' to be published by MyST: {target!r}"
        )
    candidate = (book / target).resolve()
    if not candidate.is_relative_to(book.resolve()) or not candidate.is_file():
        raise ValueError(f"{INTERACTIVE}: {context} points to a missing local file: {target!r}")


def load_interactive(book: Path) -> dict:
    path = book / INTERACTIVE
    if not path.exists():
        return {}
    raw = yaml.safe_load(path.read_text())
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{INTERACTIVE} must be a YAML mapping")
    unknown_top = set(raw) - {"pages"}
    if unknown_top:
        raise ValueError(f"{INTERACTIVE}: unknown top-level keys: {sorted(unknown_top)}")
    pages = raw.get("pages", {})
    if pages is None:
        return {}
    if not isinstance(pages, dict):
        raise ValueError(f"{INTERACTIVE}: 'pages' must be a mapping")
    validated = {}
    for source, page in pages.items():
        if not isinstance(source, str) or not source.endswith(".ipynb"):
            raise ValueError(f"{INTERACTIVE}: interactive pages must be .ipynb paths: {source!r}")
        if not (book / source).is_file():
            raise ValueError(f"{INTERACTIVE} lists a page that does not exist: {source}")
        if page is None:
            page = {}
        if not isinstance(page, dict):
            raise ValueError(f"{INTERACTIVE}: settings for {source} must be a mapping")
        unknown_keys = set(page) - {"host", "python", "data", "static"}
        if unknown_keys:
            raise ValueError(f"{INTERACTIVE}: unknown keys for {source}: {sorted(unknown_keys)}")
        if "host" in page and (not isinstance(page["host"], str) or not page["host"].strip()):
            raise ValueError(f"{INTERACTIVE}: host for {source} must be a non-empty string")
        if "python" in page:
            py = page["python"]
            if not isinstance(py, str) or not py.strip():
                raise ValueError(f"{INTERACTIVE}: python for {source} must be a non-empty string")
            if "*" in py and not PYTHON_GLOB_PATTERN.fullmatch(py):
                raise ValueError(f"{INTERACTIVE}: invalid python glob for {source}: {py!r}")
        if "data" in page:
            data = page["data"]
            if not isinstance(data, dict):
                raise ValueError(f"{INTERACTIVE}: data for {source} must be a mapping")
            unknown_data = set(data) - {"urls", "datalad", "maxFileMB"}
            if unknown_data:
                raise ValueError(f"{INTERACTIVE}: unknown data keys for {source}: {sorted(unknown_data)}")
            if "maxFileMB" in data:
                limit = data["maxFileMB"]
                if isinstance(limit, bool) or not isinstance(limit, (int, float)) or limit <= 0:
                    raise ValueError(f"{INTERACTIVE}: data.maxFileMB for {source} must be a positive number")
            if "urls" in data:
                urls = data["urls"]
                if not isinstance(urls, dict):
                    raise ValueError(f"{INTERACTIVE}: data.urls for {source} must be a mapping")
                for src_url, dst_url in urls.items():
                    if not isinstance(src_url, str) or not src_url.strip() or not isinstance(dst_url, str) or not dst_url.strip():
                        raise ValueError(f"{INTERACTIVE}: data.urls entries for {source} must be non-empty strings")
                    _validate_relative_site_path(book, dst_url, f"data.urls[{src_url!r}] for {source}")
            if "datalad" in data:
                datalad = data["datalad"]
                if not isinstance(datalad, dict):
                    raise ValueError(f"{INTERACTIVE}: data.datalad for {source} must be a mapping")
                for ds_url, spec in datalad.items():
                    if not isinstance(ds_url, str) or not ds_url.strip() or not isinstance(spec, dict):
                        raise ValueError(f"{INTERACTIVE}: data.datalad entries for {source} must map URL to a mapping")
                    if set(spec) == {"openneuro"}:
                        if not isinstance(spec["openneuro"], str) or not spec["openneuro"].strip():
                            raise ValueError(f"{INTERACTIVE}: openneuro id for {source} must be a non-empty string")
                    elif set(spec) == {"index"}:
                        if not isinstance(spec["index"], str) or not spec["index"].strip():
                            raise ValueError(f"{INTERACTIVE}: index path for {source} must be a non-empty string")
                        _validate_relative_site_path(book, spec["index"], f"data.datalad[{ds_url!r}].index for {source}")
                    else:
                        raise ValueError(
                            f"{INTERACTIVE}: data.datalad[{ds_url!r}] for {source} must specify only 'openneuro' or 'index'"
                        )
        if "static" in page:
            rules = page["static"]
            if not isinstance(rules, list):
                raise ValueError(f"{INTERACTIVE}: static for {source} must be a list")
            for rule in rules:
                if not isinstance(rule, dict) or set(rule) != {"match", "reason"}:
                    raise ValueError(f"{INTERACTIVE}: static rules for {source} must have exact keys 'match' and 'reason'")
                if not isinstance(rule["match"], str) or not rule["match"] or not isinstance(rule["reason"], str) or not rule["reason"].strip():
                    raise ValueError(f"{INTERACTIVE}: static rule 'match' and 'reason' for {source} must be non-empty strings")
        validated[source] = page
    return validated


def interactive_page(notebook: dict, page: dict) -> dict:
    """The runtime's settings for one page: its container, data and the cells that stay static.

    Must be called after per-cell merge_streams() and embed_widgets() so static replays
    capture the finalized outputs without mutating notebook cells.
    """
    settings = {"host": page.get("host", "neurodesktop-lite")}
    for key in ("python", "data"):
        if key in page:
            settings[key] = page[key]
    static = []
    seen_hashes: set[str] = set()
    for rule in page.get("static", []):
        matched = [cell for cell in notebook["cells"] if cell["cell_type"] == "code"
                   and rule["match"] in "".join(cell["source"])]
        if not matched:
            raise ValueError(f"{INTERACTIVE}: no code cell matches {rule['match']!r}")
        for cell in matched:
            digest = hashlib.sha256("".join(cell["source"]).strip().encode()).hexdigest()
            if digest in seen_hashes:
                continue
            seen_hashes.add(digest)
            # The runtime shows the saved outputs again when the reader runs the cell.
            static.append({
                "sha256": digest,
                "reason": rule["reason"],
                "outputs": json.loads(json.dumps(cell.get("outputs", []))),
            })
    if static:
        settings["static"] = static
    return settings


def require_edu_runtime(runtime_source: Path) -> None:
    missing = [name for name in RUNTIME_REQUIRED_FILES if not (runtime_source / name).is_file()]
    if missing:
        raise FileNotFoundError(
            f"The browser runtime in {runtime_source} is missing {missing}; "
            "run python .github/scripts/install_edu_runtime.py"
        )


def require_oxipng() -> None:
    if shutil.which("oxipng") is None:
        raise FileNotFoundError("oxipng is required; run python .github/scripts/install_oxipng.py")


def optimize_png(path: Path) -> None:
    result = subprocess.run(["oxipng", "-o", "2", "--strip", "safe", "--", str(path)],
                            capture_output=True, text=True)
    if result.returncode:
        diagnostic = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else ""
        decoder_errors = {
            f"{path}: Invalid PNG header detected",
            f"{path}: Missing data in the file; the file is truncated",
        }
        if result.returncode == 1 and diagnostic in decoder_errors:
            print(f"::warning::Left {path.name} unoptimized: {diagnostic}")
        else:
            raise RuntimeError(f"oxipng failed for {path} (exit {result.returncode}): {result.stderr.strip()}")


def merge_streams(outputs: list[dict]) -> list[dict]:
    """Join each cell's stdout and stderr into one block apiece, as Jupyter Book 1 did (nb_merge_streams)."""
    merged, streams, parts = [], {}, {}
    for output in outputs:
        if output["output_type"] != "stream":
            merged.append(output)
        elif output["name"] in streams:
            # Join once at the end: appending to a growing string is quadratic for chatty cells.
            parts[output["name"]].append("".join(output["text"]))
        else:
            stream = dict(output)
            streams[output["name"]] = stream
            parts[output["name"]] = ["".join(output["text"])]
            merged.append(stream)
    for name, stream in streams.items():
        if len(parts[name]) > 1:
            stream["text"] = "".join(parts[name])
        if "\r" in "".join(stream["text"]):
            # Keep only the final state of lines redrawn with carriage returns (progress bars).
            # Per line, keep what follows the last carriage return that is not the line's final
            # character. A regex (".*\r(?=[^\n])") does the same but is quadratic on long lines.
            lines = "".join(stream["text"]).replace("\r\n", "\n").split("\n")
            stream["text"] = "\n".join(line[line.rfind("\r", 0, len(line) - 1) + 1:] for line in lines)
    return merged


# When several registry entries name the same page, the first state listed here wins.
REVIEW_STATE_PRECEDENCE = ("stale", "reviewed", "in-progress", "queued", "unreviewed")


def _review_issue_tiebreak(entry: dict) -> tuple[int, int, str]:
    """Prefer the highest GitHub issue number, matching generate_reviews_registry.py."""
    url = str(entry.get("review_issue_url") or "")
    match = re.search(r"/issues/(\d+)$", url)
    if match:
        return (0, -int(match[1]), url)
    return (1, 0, url)


def find_review_entry(source: Path, review_id: str | None, reviews: dict) -> dict | None:
    """Return the registry entry behind a page's review badge, or None for no badge.

    A page's own nd_review_id always wins; an ID missing from the registry still shows
    Unreviewed. A page without an ID falls back to the registry's source_path, so the badge
    survives a lost ID, and pages the registry does not index keep showing no badge.
    """
    normalized_id = str(review_id).strip() if review_id is not None else ""
    if normalized_id:
        return reviews.get(normalized_id, {})
    matches = [entry for entry in reviews.values()
               if isinstance(entry, dict) and entry.get("source_path") == source.as_posix()]
    if not matches:
        return None
    rank = {state: index for index, state in enumerate(REVIEW_STATE_PRECEDENCE)}
    return min(matches, key=lambda entry: (
        rank.get(entry.get("state"), len(rank)), _review_issue_tiebreak(entry)
    ))


INTERACTIVE_NOTE = (
    ":::{admonition} Run this page in your browser\n"
    ":class: nd-interactive\n\n"
    "The code cells on this page can run here, in Neurodesk containers loaded into your browser. "
    "Open **Launch → Launch locally (in browser)** (or click the power button at the top of the page), "
    "then run the cells in order. "
    "Starting takes a minute or two, and tools run slower than on a computer. "
    "Needs a recent Chrome or Edge.\n"
    ":::"
)


def controls(source: Path, review_id: str | None, reviews: dict, settings: dict, interactive: bool = False) -> str:
    blocks = []
    entry = find_review_entry(source, review_id, reviews)
    if entry is not None:
        state = entry.get("state", "unreviewed")
        labels = {"reviewed": "Reviewed", "in-progress": "Under review", "stale": "Review out-of-date"}
        if state not in labels:
            state = "unreviewed"
        links = [link(label, entry[key]) for key, label in (
            ("review_issue_url", "review issue"), ("doi_url", "DOI")
        ) if entry.get(key)]
        if state in {"reviewed", "stale"}:
            links.extend(link("@" + login, "https://github.com/" + quote(login, safe=""))
                         for login in entry.get("reviewers", []))
        blocks.append(
            f":::{{admonition}} {labels.get(state, 'Unreviewed')}\n"
            f":class: nd-review-badge nd-review-badge--{state}\n\n"
            + " · ".join(links) + "\n:::"
        )
    if source.suffix == ".ipynb":
        repo = settings["repository"]
        query = urlencode({
            "repo": repo, "urlpath": f"lab/tree/{repo.rsplit('/', 1)[1]}/books/{source.as_posix()}",
            "branch": settings["branch"],
        }, safe="/")
        links = ["- " + link(hub["text"], hub["url"].rstrip("/") + "/hub/user-redirect/git-pull?" + query)
                 for hub in settings["hubs"]]
        blocks.append(":::{dropdown} Run this notebook\n:class: nd-launch\n\n" + "\n".join(links) + "\n:::")
    if interactive:
        blocks.append(INTERACTIVE_NOTE)
    return "\n\n".join(blocks)


def streamline_header(text: str, authors: bool, date: bool) -> str:
    """The page header owns author/date metadata; preserve code and narrative text."""
    labels = (["authors?"] if authors else []) + (["date", "last updated"] if date else [])
    if not labels:
        return text
    pattern = re.compile(r"^\s*(?:\*\*|__)?(?:" + "|".join(labels)
                         + r")(?:\*\*|__)?\s*:(?:\*\*|__)?[^\n]*$", re.I)
    lines, fence = [], None
    for line in text.splitlines(keepends=True):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if marker:
            if fence is None:
                fence = marker[1]
            elif marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = None
        if fence is None and pattern.fullmatch(line.rstrip("\n")):
            continue
        lines.append(line)
    return "".join(lines)


def prepare(book: Path, stage: Path, pages: list[Path], toc: list[dict], settings: dict, dois: dict,
            interactive: dict | None = None) -> dict:
    """Stages the book for MyST and returns the runtime settings of the interactive pages."""
    interactive = interactive or {}
    runtime_pages = {}
    shutil.copytree(book, stage, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("_build", ".ipynb_checkpoints", "_ext", INTERACTIVE))
    config = yaml.safe_load((book / "myst.yml").read_text())
    config["project"]["toc"] = toc
    if interactive:
        # Thebe's "lite" kernel is the Neurodesk runtime (thebe-lite.min.js is replaced in finish).
        # MyST only takes this setting for the whole project; review-badge.css shows its
        # power button on the pages that carry the nd-interactive note.
        config["project"]["jupyter"] = {"lite": True}
    (stage / "myst.yml").write_text(yaml.safe_dump(config, sort_keys=False))
    registry = book / "_static/reviews.json"
    reviews = json.loads(registry.read_text()).get("reviews", {}) if registry.exists() else {}
    for source in pages:
        path = stage / source
        notebook = json.loads(path.read_text()) if source.suffix == ".ipynb" else None
        if notebook is not None:
            cells = notebook["cells"]
            first = cells[0] if cells and cells[0]["cell_type"] == "markdown" else None
            text = "".join(first["source"]) if first else ""
        else:
            text = path.read_text()
        markdown = "\n".join("".join(c["source"]) for c in notebook["cells"]
                             if c["cell_type"] == "markdown") if notebook is not None else text
        headings = {heading_id(h) for h in re.findall(r"(?m)^#{1,6} (.+)$", markdown)}
        meta, body = frontmatter(text)
        # MyST only extracts a title at the beginning of the first cell. A preamble or an
        # introductory cell otherwise leaves a second, identical H1 in the article.
        if notebook is not None and not meta.get("title") and not re.match(r"\s*# ", body):
            for cell in cells:
                if cell["cell_type"] != "markdown":
                    continue
                content = body if cell is first else "".join(cell["source"])
                title = re.search(r"(?m)^# ([^\n]+)\n?", content)
                if title:
                    meta["title"] = title[1].strip()
                    content = content[:title.start()] + content[title.end():]
                    if cell is first:
                        body = content
                    else:
                        cell["source"] = content.splitlines(keepends=True)
                    break
        meta["execute"] = {"skip": True}
        if source.as_posix() in interactive and notebook is None:
            raise ValueError(f"{INTERACTIVE}: only notebooks can be interactive: {source}")
        nb_meta = (notebook or {}).get("metadata")
        nb_review_id = nb_meta.get("nd_review_id") if isinstance(nb_meta, dict) else None
        review_id = next(
            (str(val).strip() for val in (meta.get("nd_review_id"), nb_review_id)
             if val is not None and str(val).strip()),
            None,
        )
        authors = extract_authors_from_content(str(book / source))
        if authors and not meta.get("authors"):
            meta["authors"] = [{"name": name} for name in authors]
        if meta.get("authors"):
            meta.pop("author", None)
        body = streamline_header(body, bool(meta.get("authors")), bool(meta.get("date")))
        if notebook is not None:
            for cell in cells:
                if cell["cell_type"] == "code":
                    break
                if cell["cell_type"] == "markdown" and cell is not first:
                    cell["source"] = streamline_header(
                        "".join(cell["source"]), bool(meta.get("authors")), bool(meta.get("date"))
                    ).splitlines(keepends=True)
        doi = dois.get("books/" + source.as_posix(), {}).get("doi_url")
        if doi:
            meta["doi"] = doi.removeprefix("https://doi.org/")
        repo_path = "books/" + quote(source.as_posix())
        meta["github"] = f"{settings['repository']}/blob/{settings['branch']}/{repo_path}"
        # GitHub's web editor shows executed notebooks (often several MB of outputs) as an empty
        # document; github.dev opens them in VS Code's notebook editor instead.
        editor = (settings["repository"].replace("://github.com/", "://github.dev/") + "/blob"
                  if notebook is not None else settings["repository"] + "/edit")
        meta["edit_url"] = f"{editor}/{settings['branch']}/{repo_path}"
        meta["downloads"] = [{
            "url": settings["base_url"] + "/_sources/" + quote(source.as_posix()),
            "title": "Download source notebook" if notebook is not None else "Download source",
            "filename": source.name, "static": False,
        }]
        extra = controls(source, review_id, reviews, settings, source.as_posix() in interactive)
        body = adapt_markdown(body, headings)
        heading = re.match(r"(\s*# [^\n]+(?:\n|\Z))(.*)", body, re.S)
        if heading:
            body = heading[1].rstrip("\n") + "\n\n" + extra + "\n\n" + heading[2]
        else:
            body = extra + "\n\n" + body
        text = "---\n" + yaml.safe_dump(meta, sort_keys=False) + "---\n" + body
        if notebook is not None:
            for cell in cells:
                if cell["cell_type"] == "markdown":
                    cell["source"] = adapt_markdown("".join(cell["source"]), headings).splitlines(keepends=True)
                elif cell["cell_type"] == "code":
                    cell["outputs"] = merge_streams(cell.get("outputs", []))
                    # MyST parses scroll-output but the book theme ignores it. The theme does add a
                    # cell's metadata class to the rendered block, so review-badge.css can cap it.
                    if "scroll-output" in cell.get("metadata", {}).get("tags", []):
                        cell["metadata"]["class"] = "nd-scroll-output"
            if first is not None:
                first["source"] = text.splitlines(keepends=True)
            else:
                cells.insert(0, {"cell_type": "markdown", "id": "neurodesk-publication",
                                 "metadata": {}, "source": text.splitlines(keepends=True)})
            embed_widgets(notebook, stage, source, settings["base_url"])
            if source.as_posix() in interactive:
                runtime_pages[source.as_posix()] = interactive_page(notebook, interactive[source.as_posix()])
            path.write_text(json.dumps(notebook, ensure_ascii=False, indent=1) + "\n")
        else:
            path.write_text(text)
    return runtime_pages


# MyST theme 2.x writes built assets under _public/; 1.x used build/.
ASSET_DIRS = ("_public", "build")
ASSET_URL_PATTERN = re.compile(r"(?:^|/)(" + "|".join(ASSET_DIRS) + r")/(.+)$")
SHARED_SCREENSHOT_PATTERN = re.compile(
    r"^https://raw\.githubusercontent\.com/neurodesk/media/[^/]+/screenshots/"
)
TURBO_STREAM_ENQUEUE = re.compile(
    r'(window\.__reactRouterContext\.streamController\.enqueue\()("(?:[^"\\]|\\.)*")(\);)'
)


def _escape_script_json(value: str) -> str:
    encoded = json.dumps(value, ensure_ascii=False)
    for char, replacement in (("&", r"\u0026"), (">", r"\u003e"), ("<", r"\u003c"),
                              ("\u2028", r"\u2028"), ("\u2029", r"\u2029")):
        encoded = encoded.replace(char, replacement)
    return encoded


def _url_pattern(urls) -> re.Pattern[str]:
    return re.compile(
        r'(?<=["\'\s=])(?:'
        + "|".join(re.escape(url) for url in sorted(urls, key=len, reverse=True))
        + r')(?=["\'\\\s,>]|$)'
    )


def _rewrite_turbo_stream(text: str, optimized: set[str], replacements: dict[str, str] | None = None) -> str:
    """Strip urlOptimized keys and rewrite asset URLs in React Router 8 turbo-stream payloads."""
    matches = list(TURBO_STREAM_ENQUEUE.finditer(text))
    if not matches:
        return text
    payload = "".join(json.loads(match[2]) for match in matches)
    changed = False
    lines = []
    # Turbo-stream separates records strictly with LF; str.splitlines() would split inside
    # JSON strings on Unicode line separators like U+2028 / U+2029.
    for line in payload.split("\n"):
        if line.startswith("["):
            arr = json.loads(line)
            if isinstance(arr, list):
                line_changed = False
                if optimized:
                    key_names = {f"_{i}" for i, item in enumerate(arr) if item == "urlOptimized"}
                    if key_names:
                        for item in arr:
                            if not isinstance(item, dict):
                                continue
                            for key in list(item):
                                val = item[key]
                                if (key in key_names and isinstance(val, int) and not isinstance(val, bool)
                                        and 0 <= val < len(arr)
                                        and isinstance(arr[val], str) and arr[val] in optimized):
                                    del item[key]
                                    line_changed = True
                if replacements:
                    for index, item in enumerate(arr):
                        if isinstance(item, str) and item in replacements:
                            arr[index] = replacements[item]
                            line_changed = True
                if line_changed:
                    line = json.dumps(arr, ensure_ascii=False, separators=(",", ":"))
                    changed = True
        lines.append(line)
    if not changed:
        return text
    rewritten = matches[0][1] + _escape_script_json("\n".join(lines)) + matches[0][3]
    parts = []
    pos = 0
    for index, match in enumerate(matches):
        parts.append(text[pos:match.start()])
        if index == 0:
            parts.append(rewritten)
        pos = match.end()
    parts.append(text[pos:])
    return "".join(parts)


def _replace_urls_in_html(text: str, urls: re.Pattern[str], replacements: dict[str, str]) -> str:
    """Replace asset URLs with context-appropriate escaping in HTML attributes vs inline scripts."""
    parts = re.split(r"(<script\b[^>]*>.*?</script>)", text, flags=re.S | re.I)
    for index, part in enumerate(parts):
        if index % 2 == 1:
            parts[index] = urls.sub(lambda m: _escape_script_json(replacements[m[0]])[1:-1], part)
        else:
            parts[index] = urls.sub(lambda m: html.escape(replacements[m[0]], quote=True), part)
    return "".join(parts)


def preserve_screenshot_pngs(built: Path) -> int:
    """Serve lossless tutorial PNGs instead of MyST's lossy WebP alternatives."""
    optimized = set()

    def collect(value):
        if isinstance(value, dict):
            origin = value.get("urlSource", "")
            if (value.get("type") == "image" and isinstance(origin, str)
                    and origin.startswith("/static/tutorials/") and origin.endswith(".png")
                    and value.get("urlOptimized")):
                optimized.add(value["urlOptimized"])
            for child in value.values():
                collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    for path in built.glob("*.json"):
        collect(json.loads(path.read_text()))
    if not optimized:
        return 0
    urls = _url_pattern(optimized)
    property_pattern = re.compile(
        r'(,\s*)?(?<!\\)"urlOptimized"\s*:\s*(?:'
        + "|".join(re.escape(json.dumps(url)) for url in optimized) + r')(\s*,)?'
    )
    for path in built.rglob("*"):
        if path.suffix not in {".html", ".json"} or "_sources" in path.relative_to(built).parts:
            continue
        original = path.read_text()
        text = property_pattern.sub(lambda m: "," if m[1] and m[2] else "", original)
        if path.suffix == ".html":
            text = _rewrite_turbo_stream(text, optimized)
        text = re.sub(r"<source\b[^>]*>", lambda m: "" if urls.search(m[0]) else m[0], text)
        # Without urlOptimized the React image component renders an img directly.
        # Match that structure in the exported HTML to preserve hydration.
        text = re.sub(r"<picture\b[^>]*>(\s*<img\b[^>]*>\s*)</picture>", r"\1", text)
        if text != original:
            if path.suffix == ".json":
                json.loads(text)
            path.write_text(text)
    return len(optimized)


def externalize_shared_images(built: Path) -> int:
    """Keep the shared screenshot library external in HTML and client navigation data."""
    replacements = {}
    optimized = set()
    cached_files = set()

    def collect(value):
        if isinstance(value, list):
            for child in value:
                collect(child)
        elif isinstance(value, dict):
            origin = value.get("urlSource", "")
            if value.get("type") == "image" and isinstance(origin, str) and SHARED_SCREENSHOT_PATTERN.match(origin):
                for key in ("url", "urlOptimized"):
                    local = value.get(key)
                    match = ASSET_URL_PATTERN.search(urlsplit(local).path) if isinstance(local, str) else None
                    if not match or urlsplit(local).scheme or urlsplit(local).netloc:
                        continue
                    asset_root = (built / match[1]).resolve()
                    cached = (asset_root / unquote(match[2])).resolve()
                    if not cached.is_relative_to(asset_root):
                        raise ValueError(f"Unexpected shared-image cache path: {local}")
                    replacements[local] = origin
                    cached_files.add(cached)
                    if key == "urlOptimized":
                        optimized.add(local)
            for child in value.values():
                collect(child)

    # These are the same article records used by the browser after client-side navigation.
    for path in built.glob("*.json"):
        collect(json.loads(path.read_text()))
    if not replacements:
        return 0
    urls = _url_pattern(replacements)
    optimized_property = re.compile(
        r'(,\s*)?(?<!\\)"urlOptimized"\s*:\s*(?:'
        + "|".join(re.escape(json.dumps(url)) for url in optimized) + r')(\s*,)?'
    ) if optimized else None
    for path in built.rglob("*"):
        if path.suffix not in {".html", ".json"} or "_sources" in path.relative_to(built).parts:
            continue
        text = original = path.read_text()
        if optimized_property:
            # Remove the property, rather than publishing a PNG as a WebP picture source.
            text = optimized_property.sub(lambda m: "," if m[1] and m[2] else "", text)
        if path.suffix == ".html":
            text = _rewrite_turbo_stream(text, optimized, replacements)
            text = re.sub(r"<source\b[^>]*>",
                          lambda m: "" if urls.search(m[0]) else m[0], text)
            text = re.sub(r"<picture\b[^>]*>(\s*<img\b[^>]*>\s*)</picture>", r"\1", text)
            text = _replace_urls_in_html(text, urls, replacements)
        else:
            text = urls.sub(lambda m: json.dumps(replacements[m[0]], ensure_ascii=False)[1:-1], text)
        if text != original:
            if path.suffix == ".json":
                json.loads(text)  # Fail before publication if a future serializer changes shape.
            path.write_text(text)
    for path in cached_files:
        path.unlink(missing_ok=True)
    return len(set(replacements.values()))


def strip_outputs(notebook: dict) -> dict:
    """Drops saved results from a notebook in place, keeping its source, cell metadata and IDs."""
    for cell in notebook["cells"]:
        if cell["cell_type"] == "code":
            cell["outputs"] = []
            cell["execution_count"] = None
    notebook.get("metadata", {}).pop("widgets", None)
    return notebook


def export_source(source: Path, target: Path) -> None:
    """Writes the download copy of a page. The rendered page already shows a notebook's outputs."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.suffix == ".ipynb":
        notebook = strip_outputs(json.loads(source.read_text(encoding="utf-8")))
        target.write_text(json.dumps(notebook, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    else:
        shutil.copyfile(source, target)


def install_runtime(built: Path, routes: dict, runtime_pages: dict,
                    runtime_source: Path | None = None) -> None:
    """Puts the browser runtime where MyST's Thebe looks for its lite kernel, for the interactive pages."""
    bundle = built / RUNTIME
    if not runtime_pages:
        shutil.rmtree(bundle, ignore_errors=True)
        return
    if runtime_source is not None:
        require_edu_runtime(runtime_source)
        shutil.rmtree(bundle, ignore_errors=True)
        shutil.copytree(runtime_source, bundle, ignore=shutil.ignore_patterns(".installed-sha256"))
    else:
        require_edu_runtime(bundle)
    shutil.copyfile(bundle / "thebe-lite.min.js", built / "thebe-lite.min.js")
    interactive_routes = sorted(routes[source] for source in runtime_pages)
    sw_text = (bundle / "neurodesk-sw.js").read_text()
    if SW_ROUTES_PLACEHOLDER not in sw_text:
        raise ValueError(f"{RUNTIME / 'neurodesk-sw.js'} is missing the routes placeholder {SW_ROUTES_PLACEHOLDER!r}")
    inlined_sw = sw_text.replace(SW_ROUTES_PLACEHOLDER, json.dumps(interactive_routes), 1)
    (bundle / "neurodesk-sw.js").write_text(inlined_sw)
    (built / "neurodesk-sw.js").write_text(inlined_sw)
    # MyST's own thebe-lite chunks (Pyodide) are not used by the replacement.
    for directory in (built, *(built / asset_dir for asset_dir in ASSET_DIRS)):
        for chunk in directory.glob("*.thebe-lite.min.js*"):
            chunk.unlink()
    static_dir = bundle / "static"
    pages_manifest = {}
    for source, page in runtime_pages.items():
        route = routes[source]
        entry = {key: value for key, value in page.items() if key != "static"}
        if "static" in page:
            static_dir.mkdir(parents=True, exist_ok=True)
            name = hashlib.sha256(route.encode()).hexdigest()[:16] + ".json"
            (static_dir / name).write_text(json.dumps(page["static"], ensure_ascii=False, indent=1) + "\n")
            entry["staticFile"] = f"static/{name}"
        pages_manifest[route] = entry
    (bundle / "pages.json").write_text(json.dumps({"pages": pages_manifest}, ensure_ascii=False, indent=1) + "\n")


def finish(stage: Path, raw: Path, output: Path, pages: list[Path], settings: dict,
           runtime_pages: dict | None = None, runtime_source: Path | None = None) -> None:
    require_oxipng()
    built = stage / "_build/html"
    routes = {}
    for path in (stage / "_build/site/content").glob("*.json"):
        article = json.loads(path.read_text())
        source = article.get("location", "").lstrip("/")
        if Path(source) in pages:
            route = "" if article["slug"] == "index" else article["slug"].replace(".", "/") + "/"
            if source in routes or route in routes.values():
                raise ValueError(f"Duplicate exported route: {source}")
            routes[source] = route
    if set(routes) != {p.as_posix() for p in pages}:
        raise ValueError(f"Missing exported pages: {set(map(str, pages)) - set(routes)}")
    # MyST pages only work under base_url. Copies served elsewhere (neurodesk.github.io/neurodeskedu,
    # neurodesk.org/example-notebooks) forward to the same page on the canonical site.
    base = settings["base_url"] + "/"
    guard = (f"<script>if (!location.pathname.startsWith({json.dumps(base)})) location.replace("
             f"{json.dumps(settings['site_url'] + base)} + location.pathname.split('/').slice(2).join('/')"
             " + location.search + location.hash);</script>")
    launch = "".join(f'<script src="{html.escape(base, quote=True)}_static/{name}" defer></script>'
                     for name in ("launch-menu.js", "home-button.js", "widget-resize.js"))
    runtime_pages = runtime_pages or {}
    if runtime_pages:
        # Inject the lightweight route-aware loader site-wide so client-side sidebar navigation
        # into interactive tutorials initializes the Workspace dock and autostart behavior.
        launch += f'<script src="{html.escape(base, quote=True)}{RUNTIME.as_posix()}/page.js" defer></script>'
    for source in pages:
        page = built / routes[source.as_posix()] / "index.html"
        text = page.read_text()
        authors = extract_authors_from_content(str(raw / source))
        tags = [f'<meta name="citation_author" content="{html.escape(name, quote=True)}">' for name in authors]
        if authors:
            names = html.escape(", ".join(authors), quote=True)
            tags += [f'<meta name="author" content="{names}">', f'<meta property="article:author" content="{names}">']
        text = re.sub(r"<head[^>]*>", lambda head: head[0] + guard + launch, text, count=1)
        # Keep stylesheet URLs identical to MyST's serialized client data. Rewriting
        # only the HTML head causes React hydration errors on every fresh page load.
        page.write_text(text.replace("</head>", "".join(tags) + "</head>", 1))
        export_source(raw / source, built / "_sources" / source)

    aliases = {p.with_suffix("").as_posix(): p.as_posix() for p in pages}
    aliases.update(settings.get("redirects", {}))
    for old, source in aliases.items():
        path = built / (old + ".html")
        if path.exists():
            raise ValueError(f"Redirect would overwrite an exported page: {path}")
        target = os.path.relpath(built / routes[source], path.parent).replace(os.sep, "/") + "/"
        target = quote(target, safe="/.")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            '<!doctype html><html><head><meta charset="utf-8"><meta name="robots" content="noindex">'
            f'<meta http-equiv="refresh" content="0; url={html.escape(target, quote=True)}">'
            f'<script>location.replace({json.dumps(target)} + location.search + location.hash);</script>'
            f'</head><body><a href="{html.escape(target, quote=True)}">Continue to the page</a></body></html>\n'
        )
    # MyST publishes static_files at the site root and again under the theme asset directory
    # (_public/ in myst-theme 2.x, build/ in 1.x); pages only use the root copy.
    # MyST also exports every notebook there; the Downloads menu serves the raw source from _sources.
    for asset_dir in ASSET_DIRS:
        shutil.rmtree(built / asset_dir / "_static", ignore_errors=True)
        for export in (built / asset_dir).glob("*.ipynb"):
            export.unlink()
    install_runtime(built, routes, runtime_pages, runtime_source=runtime_source)
    shared_images = externalize_shared_images(built)
    if shared_images:
        print(f"Linked {shared_images} shared screenshots directly to neurodesk/media")
    lossless_images = preserve_screenshot_pngs(built)
    if lossless_images:
        print(f"Preserved {lossless_images} lossless tutorial PNGs")
    (built / ".nojekyll").touch()
    (built / "neurodesk-pages.json").write_text(json.dumps(routes, indent=2) + "\n")
    # Lossless recompression saves about a third of the figure bytes. _sources is left alone.
    pngs = [p for p in built.rglob("*.png") if p.relative_to(built).parts[0] != "_sources"]
    with ProcessPoolExecutor() as pool:
        list(pool.map(optimize_png, pngs))
    oversized = [str(p.relative_to(built)) for p in built.rglob("*") if p.is_file() and p.stat().st_size >= 100 * 1024**2]
    if oversized:
        raise ValueError(f"Files exceed the GitHub Pages publication limit: {oversized}")
    if output.exists():
        shutil.rmtree(output)
    shutil.copytree(built, output)
    print(f"Published {len(routes)} pages and {len(aliases)} legacy redirects to {output}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--book", type=Path, default=Path("books"))
    parser.add_argument("--raw-books", type=Path)
    parser.add_argument("--doi-mapping", type=Path, default=Path("doi-mapping.json"))
    parser.add_argument("--base-url")
    parser.add_argument("--edu-runtime", type=Path)
    args = parser.parse_args()
    require_oxipng()
    book = args.book.resolve()
    raw = (args.raw_books or book).resolve()
    stage = book / "_build/myst-source"
    if stage.exists():
        shutil.rmtree(stage)
    settings = yaml.safe_load((book / "publishing.yml").read_text())
    if args.base_url is not None:
        settings["base_url"] = args.base_url.rstrip("/")
    pages, toc = discover(book)
    dois = json.loads(args.doi_mapping.read_text()) if args.doi_mapping.exists() else {}
    interactive = load_interactive(book)
    runtime_source = (args.edu_runtime or (book / "_build/neurodesk-runtime")).resolve()
    if interactive:
        require_edu_runtime(runtime_source)
    runtime_pages = prepare(book, stage, pages, toc, settings, dois, interactive)
    subprocess.run(["jupyter-book", "build", "--html", "--ci"], cwd=stage,
                   env={**os.environ, "BASE_URL": settings["base_url"]}, check=True)
    finish(stage, raw, book / "_build/html", pages, settings, runtime_pages,
           runtime_source=runtime_source if interactive else None)


if __name__ == "__main__":
    main()
