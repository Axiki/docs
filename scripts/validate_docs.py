"""Validate Mintlify routes and content without treating valid routes as broken files.

Run `python scripts/validate_docs.py --external` to check unique public URLs.
External network failures other than 404/410 are reported as inconclusive.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
from html import unescape
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, unquote
from urllib.request import Request, urlopen
import argparse
import json
import re
import sys


ROOT = Path(__file__).resolve().parents[1]
DOCS = json.loads((ROOT / "docs.json").read_text(encoding="utf-8"))
ERRORS: list[str] = []
WARNINGS: list[str] = []
DOCS_HOSTS = {"docs.lynkacrm.com", "www.docs.lynkacrm.com"}
CANONICAL_URL = "https://docs.lynkacrm.com"
IGNORED_MARKDOWN = {
    "README.md",
    "MINTLIFY_BROKEN_LINK_RECONCILIATION.md",
    "OFFERINGS_USAGE_RULES_AUDIT.md",
    "docs-merge-handoff.internal.txt",
}


def collect_routes(node: object, result: list[str]) -> None:
    if isinstance(node, str):
        result.append(node)
    elif isinstance(node, list):
        for item in node:
            collect_routes(item, result)
    elif isinstance(node, dict):
        root = node.get("root")
        if isinstance(root, str):
            result.append(root)
        for key in ("pages", "groups", "tabs", "anchors", "dropdowns", "products", "versions", "languages", "menu"):
            if key in node:
                collect_routes(node[key], result)


def resolve_route(route: str) -> Path | None:
    """Resolve Mintlify's extensionless public route to its source file."""
    route = unquote(route.strip("/"))
    base = ROOT / route if route else ROOT
    candidates = [
        base.with_suffix(".mdx") if base.suffix not in {".md", ".mdx"} else base,
        base.with_suffix(".md") if base.suffix not in {".md", ".mdx"} else base,
        base / "index.mdx",
        base / "index.md",
    ]
    matches = [candidate for candidate in candidates if candidate.is_file()]
    return matches[0] if matches else None


def public_markdown_files() -> list[Path]:
    return [
        *ROOT.rglob("*.mdx"),
        *(path for path in ROOT.rglob("*.md") if path.name not in IGNORED_MARKDOWN),
    ]


def strip_code_and_frontmatter(text: str) -> str:
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            text = parts[2]
    return re.sub(r"(^|\n)\s*(```|~~~)[^\n]*\n.*?\n\s*\2\s*(?=\n|$)", "\n", text, flags=re.S)


def heading_anchors(text: str) -> set[str]:
    anchors: set[str] = set()
    duplicates: dict[str, int] = {}
    for match in re.finditer(r"^#{1,6}\s+(.+?)\s*#*\s*$", strip_code_and_frontmatter(text), re.M):
        heading = match.group(1).strip()
        explicit = re.search(r"\s*\{#([^}]+)\}\s*$", heading)
        if explicit:
            anchors.add(explicit.group(1))
            continue
        heading = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", heading)
        heading = re.sub(r"<[^>]+>", "", heading)
        heading = unescape(heading.replace("`", ""))
        slug = re.sub(r"[^\w\- ]", "", heading.lower(), flags=re.UNICODE)
        slug = re.sub(r"[\s]+", "-", slug).strip("-")
        count = duplicates.get(slug, 0)
        duplicates[slug] = count + 1
        anchors.add(slug if count == 0 else f"{slug}-{count}")
    return anchors


def check_local_target(source: Path, raw_target: str, label: str) -> None:
    target = raw_target.strip()
    if not target:
        return
    parsed = urlsplit(target)
    if parsed.scheme or parsed.netloc:
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in DOCS_HOSTS:
            return
        route = parsed.path
    elif target.startswith("/"):
        route = parsed.path
        if Path(unquote(route.lstrip("/"))).suffix not in {"", ".md", ".mdx"}:
            asset = ROOT / unquote(route.lstrip("/"))
            if not asset.is_file():
                ERRORS.append(f"Missing local asset in {source.relative_to(ROOT).as_posix()}: {raw_target}")
            return
    elif target.startswith("#"):
        route = source.relative_to(ROOT).as_posix()
    else:
        # Relative file links and image paths are resolved from the source page.
        relative = (source.parent / unquote(parsed.path)).resolve()
        if parsed.path and not relative.is_file():
            ERRORS.append(f"Missing local file in {source.relative_to(ROOT).as_posix()}: {raw_target}")
            return
        if parsed.fragment and relative.suffix in {".md", ".mdx"} and relative.is_file():
            if unquote(parsed.fragment) not in heading_anchors(relative.read_text(encoding="utf-8")):
                ERRORS.append(f"Broken section anchor in {source.relative_to(ROOT).as_posix()}: {raw_target}")
        return

    route = route.split("?", 1)[0]
    if route in {"", "/"}:
        route = "index"
    target_file = resolve_route(route)
    if target_file is None:
        ERRORS.append(f"Broken internal {label} in {source.relative_to(ROOT).as_posix()}: {raw_target}")
        return
    if parsed.fragment and target_file.suffix in {".md", ".mdx"}:
        if unquote(parsed.fragment) not in heading_anchors(target_file.read_text(encoding="utf-8")):
            ERRORS.append(f"Broken section anchor in {source.relative_to(ROOT).as_posix()}: {raw_target}")


def extract_links(text: str) -> list[str]:
    body = strip_code_and_frontmatter(text)
    links = re.findall(r"\]\(([^)]+)\)", body)
    links.extend(re.findall(r"\b(?:href|src)=[\"']([^\"']+)[\"']", body))
    return [unescape(link.strip().strip("<>")) for link in links]


def check_external(url: str) -> tuple[str, str, str]:
    headers = {"User-Agent": "LynkaDocsLinkCheck/1.0", "Accept": "text/html,application/xhtml+xml,*/*"}
    for method in ("HEAD", "GET"):
        request = Request(url, headers=headers, method=method)
        try:
            with urlopen(request, timeout=12) as response:
                return url, "ok", str(response.status)
        except HTTPError as error:
            if method == "HEAD" and error.code in {400, 403, 405, 501}:
                continue
            if error.code in {404, 410}:
                return url, "broken", str(error.code)
            if method == "HEAD" and error.code in {301, 302, 307, 308}:
                continue
            return url, "inconclusive", str(error.code)
        except (URLError, TimeoutError, OSError) as error:
            return url, "inconclusive", type(error).__name__
    return url, "inconclusive", "HEAD and GET unavailable"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--external", action="store_true", help="check unique external HTTP(S) links")
    parser.add_argument("--mintlify-report", type=Path, help="classify links from `mintlify broken-links` against file-backed routes and heading anchors")
    args = parser.parse_args()

    canonical = DOCS.get("seo", {}).get("metatags", {}).get("canonical")
    if canonical != CANONICAL_URL:
        ERRORS.append(f"Canonical domain must be {CANONICAL_URL}, found {canonical!r}")

    for config_key in ("favicon", "logo"):
        assets: list[str] = []
        def collect_assets(node: object) -> None:
            if isinstance(node, str) and node.startswith("/"):
                assets.append(node)
            elif isinstance(node, list):
                for item in node:
                    collect_assets(item)
            elif isinstance(node, dict):
                for item in node.values():
                    collect_assets(item)
        collect_assets(DOCS.get(config_key, {}))
        for asset in assets:
            if not (ROOT / unquote(asset.lstrip("/"))).is_file():
                ERRORS.append(f"Missing configured {config_key} asset: {asset}")

    routes: list[str] = []
    collect_routes(DOCS.get("navigation", {}), routes)
    routes = list(dict.fromkeys(routes))
    route_set = set(routes)

    for route in routes:
        if resolve_route(route) is None:
            ERRORS.append(f"Navigation page is missing: {route}")

    pages = public_markdown_files()
    external_urls: set[str] = set()
    for page in pages:
        rel = page.relative_to(ROOT).as_posix()
        route = rel[:-4] if rel.endswith(".mdx") else rel[:-3]
        if route not in route_set:
            ERRORS.append(f"Public markdown page is orphaned: {rel}")

        text = page.read_text(encoding="utf-8")
        if "\u2014" in text or "\u2013" in text:
            ERRORS.append(f"Unicode em/en dash found: {rel}")
        for phrase in ("Core actions", "Expected result", "When you cannot and why"):
            if phrase in text:
                ERRORS.append(f"Legacy AI scaffold phrase '{phrase}' found: {rel}")
        if re.search(r"\b(?:Sales|Agreements|Inventory|Accounting|Support|Marketing|Reporting|Tickets) Hub\b", text, re.I):
            ERRORS.append(f"Legacy customer-facing Hub name found: {rel}")
        if rel not in ("refund-policy.md", "workspace/plans.mdx") and re.search(r"\$\s*\d|\b\d+\s*(?:USD|GHS)\s*/\s*(?:mo|month)\b", text, re.I):
            ERRORS.append(f"Hardcoded price found: {rel}")

        for target in extract_links(text):
            parsed = urlsplit(target)
            if parsed.scheme in {"http", "https"} and parsed.hostname not in DOCS_HOSTS:
                external_urls.add(target)
            check_local_target(page, target, "link")

        if page.suffix == ".mdx":
            front = text.split("---", 2)[1] if text.startswith("---") and text.count("---") >= 2 else ""
            if not re.search(r"^title:\s*.+$", front, re.M):
                ERRORS.append(f"Missing title frontmatter: {rel}")
            description = re.search(r"^description:\s*[\"']?(.*?)[\"']?\s*$", front, re.M)
            if not description or len(description.group(1).strip()) < 45:
                ERRORS.append(f"Description too weak or missing: {rel}")
            if "keywords:" not in front:
                ERRORS.append(f"Missing internal search keywords: {rel}")

    for redirect in DOCS.get("redirects", []):
        destination = str(redirect.get("destination", "")).strip("/")
        if destination and resolve_route(destination) is None:
            ERRORS.append(f"Redirect destination is missing: {redirect}")

    if args.mintlify_report:
        report = args.mintlify_report.read_text(encoding="utf-8", errors="replace")
        report = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", report)
        reported = re.findall(r"^\s*⎿\s*(/[^\s]+)\s*$", report, re.M)
        resolved = 0
        unresolved: list[str] = []
        for target in reported:
            parsed = urlsplit(target)
            route = parsed.path.strip("/") or "index"
            target_file = resolve_route(route)
            if target_file is None:
                unresolved.append(target)
            elif parsed.fragment and unquote(parsed.fragment) not in heading_anchors(target_file.read_text(encoding="utf-8")):
                unresolved.append(target)
            else:
                resolved += 1
        print(f"Mintlify report reconciliation: {len(reported)} occurrences, {resolved} resolve to local pages and anchors, {len(unresolved)} unresolved.")
        for target in unresolved:
            ERRORS.append(f"Mintlify-reported link is genuinely unresolved: {target}")

    if args.external:
        print(f"Checking {len(external_urls)} unique external URLs (HTTP 404/410 are broken; other network/status errors are inconclusive).")
        results = []
        with ThreadPoolExecutor(max_workers=12) as pool:
            futures = {pool.submit(check_external, url): url for url in sorted(external_urls)}
            for future in as_completed(futures):
                results.append(future.result())
        for url, status, detail in sorted(results):
            if status == "broken":
                ERRORS.append(f"External URL returned {detail}: {url}")
            elif status == "inconclusive":
                WARNINGS.append(f"External URL could not be verified ({detail}): {url}")
        print(f"External check: {len(results) - sum(result[1] != 'ok' for result in results)} reachable, "
              f"{sum(result[1] == 'broken' for result in results)} broken, "
              f"{sum(result[1] == 'inconclusive' for result in results)} inconclusive.")

    if ERRORS:
        print("Documentation validation failed:")
        for error in ERRORS:
            print(f"- {error}")
    else:
        print(f"Documentation validation passed: {len(routes)} public routes, {len(pages)} Markdown pages, {len(DOCS.get('redirects', []))} redirects.")
    for warning in WARNINGS:
        print(f"INCONCLUSIVE: {warning}")
    return 1 if ERRORS else 0


if __name__ == "__main__":
    sys.exit(main())
