"""Static architecture and regression guards for the client bundle."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLIENT = ROOT / "client"
HTML = (CLIENT / "index.html").read_text(encoding="utf-8")
CSS = (CLIENT / "assets" / "app.css").read_text(encoding="utf-8")
SW = (CLIENT / "service-worker.js").read_text(encoding="utf-8")
JS_FILES = [CLIENT / "assets" / "app.js", *sorted((CLIENT / "assets" / "js").glob("*.js"))]
JS = "\n".join(p.read_text(encoding="utf-8") for p in JS_FILES)


def test_no_inline_scripts_blocked_by_csp():
    """CSP is `script-src 'self'`: inline <script> blocks and inline on* handlers never run (F4)."""
    for match in re.finditer(r"<script\b([^>]*)>", HTML):
        assert "src=" in match.group(1), "inline <script> would be blocked by the CSP"
    inline_handlers = re.findall(r"<[a-zA-Z][^>]*\s(on[a-z]+)\s*=", HTML, flags=re.IGNORECASE)
    assert not inline_handlers, f"inline event handlers blocked by CSP: {inline_handlers}"
    assert (CLIENT / "assets" / "theme-init.js").exists()


_RECURSIVE_AT_RULE_RE = re.compile(r"^@(?:layer|media|container|supports)\b")
_IMPORTANT_RE = re.compile(r"!\s*important\b", re.IGNORECASE)


def _skip_css_string(src: str, idx: int) -> int:
    """Advance past a single- or double-quoted CSS string literal starting at idx."""
    quote = src[idx]
    i = idx + 1
    n = len(src)
    while i < n:
        ch = src[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        i += 1
        if ch == quote:
            break
    return i


def _strip_css_comments(css: str) -> str:
    """Remove /* ... */ comments outside string literals without fusing adjacent tokens."""
    out: list[str] = []
    i = 0
    n = len(css)
    while i < n:
        ch = css[i]
        if ch in ('"', "'"):
            end = _skip_css_string(css, i)
            out.append(css[i:end])
            i = end
        elif ch == "/" and i + 1 < n and css[i + 1] == "*":
            end = css.find("*/", i + 2)
            if end == -1:
                break
            out.append(" ")
            i = end + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _collect_css_blocks(chunk: str) -> list[tuple[str, str]]:
    """Parse top-level `(head, body)` blocks in chunk, discarding `;`-terminated statements."""
    blocks: list[tuple[str, str]] = []
    i = 0
    start = 0
    n = len(chunk)
    while i < n:
        ch = chunk[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch in ('"', "'"):
            i = _skip_css_string(chunk, i)
            continue
        if ch == ";":
            start = i + 1
            i += 1
            continue
        if ch == "{":
            head = chunk[start:i].strip()
            depth = 1
            j = i + 1
            while j < n and depth > 0:
                c = chunk[j]
                if c == "\\" and j + 1 < n:
                    j += 2
                    continue
                if c in ('"', "'"):
                    j = _skip_css_string(chunk, j)
                    continue
                if c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                j += 1
            body = chunk[i + 1 : j - 1] if depth == 0 else chunk[i + 1 : j]
            blocks.append((head, body))
            start = j
            i = j
            continue
        i += 1
    return blocks


def _split_selector_list(head: str) -> list[str]:
    """Split a CSS selector list on top-level commas (outside parentheses/brackets/strings)."""
    parts: list[str] = []
    paren_depth = 0
    bracket_depth = 0
    start = 0
    i = 0
    n = len(head)
    while i < n:
        ch = head[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch in ('"', "'"):
            i = _skip_css_string(head, i)
            continue
        if ch == "(":
            paren_depth += 1
        elif ch == ")" and paren_depth > 0:
            paren_depth -= 1
        elif ch == "[":
            bracket_depth += 1
        elif ch == "]" and bracket_depth > 0:
            bracket_depth -= 1
        elif ch == "," and paren_depth == 0 and bracket_depth == 0:
            parts.append(head[start:i])
            start = i + 1
        i += 1
    parts.append(head[start:])
    return parts


def _collect_css_selectors(css: str) -> set[str]:
    """Return normalized standalone selectors defined in app.css across nested @-blocks."""
    selectors: set[str] = set()

    def walk(chunk: str) -> None:
        for head, body in _collect_css_blocks(chunk):
            if _RECURSIVE_AT_RULE_RE.match(head):
                walk(body)
            elif head and not head.startswith("@"):
                for sel in _split_selector_list(head):
                    norm = re.sub(r"\s+", "", sel).replace("\\,", "\\2c")
                    if norm:
                        selectors.add(norm)

    walk(_strip_css_comments(css))
    return selectors


def _iter_css_rules(chunk: str, at_stack: tuple[str, ...] = ()) -> list[tuple[str, str, tuple[str, ...]]]:
    """Return `(selector_head, body, at_stack)` for every non-@ rule across nested @-blocks."""
    rules: list[tuple[str, str, tuple[str, ...]]] = []
    for head, body in _collect_css_blocks(chunk):
        if _RECURSIVE_AT_RULE_RE.match(head):
            rules.extend(_iter_css_rules(body, (*at_stack, head)))
        elif head and not head.startswith("@"):
            rules.append((head, body, at_stack))
    return rules


def _extract_at_blocks(css: str, head_pattern: re.Pattern[str]) -> list[str]:
    """Extract bodies of at-rules matching head_pattern across nested @-blocks."""
    matches: list[str] = []

    def walk(chunk: str) -> None:
        for head, body in _collect_css_blocks(chunk):
            if head_pattern.match(head):
                matches.append(body)
            if _RECURSIVE_AT_RULE_RE.match(head):
                walk(body)

    walk(_strip_css_comments(css))
    return matches


def _extract_layer_blocks(css: str, layer_name: str) -> list[str]:
    """Extract all `@layer <layer_name> { ... }` bodies from comment-stripped CSS."""
    return _extract_at_blocks(css, re.compile(rf"^@layer\s+{re.escape(layer_name)}\b"))


_TAILWIND_VARIANT_RE = re.compile(
    r"^(?:sm|md|lg|xl|2xl|hover|focus|focus-visible|active|dark|disabled|group-hover):[a-zA-Z0-9_\-\[\]#/%.]+$"
)
_TAILWIND_UTILITY_RE = re.compile(
    r"^(?:-?(?:p[xytblr]?|m[xytblr]?|gap|space-[xy]|w|h|min-w|min-h|max-w|max-h|text|bg|"
    r"border(?:-[trblxy])?|rounded(?:-(?:t|r|b|l|tl|tr|bl|br))?|shadow|opacity|font|tracking|leading|"
    r"top|left|right|bottom|inset-[xy]|z|flex|grid-cols|grid-rows|col-span|row-span|justify|items|"
    r"duration|ring|from|via|to|animate|backdrop-blur|transition|cursor|select|whitespace|break|"
    r"line-clamp|overflow|divide)-"
    r"(?:\d+(?:\.\d+)?(?:/\d+)?|px|auto|full|screen|min|max|fit|none|xs|2xs|sm|md|lg|xl|\d+xl|base|"
    r"white|black|transparent|current|inherit|"
    r"(?:slate|gray|zinc|neutral|stone|red|orange|amber|yellow|lime|green|emerald|teal|cyan|sky|blue|indigo|violet|purple|fuchsia|pink|rose)-\d{2,3}(?:/\d+)?|"
    r"\[[^\]]+\]|"
    r"start|end|center|between|around|evenly|stretch|baseline|col|row|col-reverse|row-reverse|wrap|nowrap|"
    r"hidden|scroll|bold|semibold|medium|normal|light|extralight|thin|mono|sans|serif|tight|snug|relaxed|loose|"
    r"all|pointer)|"
    r"-?inset-(?:\d+(?:\.\d+)?|px|auto|full|\[[^\]]+\]))$"
)
_TAILWIND_STANDALONE_RE = re.compile(
    r"^(?:hidden|flex|grid|block|inline-flex|inline-block|relative|absolute|fixed|sticky|truncate)$"
)
_DARK_SELECTOR_RE = re.compile(
    r"(?:^|[\s,>+~(])(?:html\.dark|\[data-theme\s*=\s*['\"]dark['\"]\])(?=$|[\s,.:#\[>+~)])"
)
_COLOR_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}(?![0-9a-zA-Z_-])|rgba?\s*\(|oklch\s*\(|hsl\s*\(")


def _is_tailwind_utility(token: str, *, allow_standalone: bool = False) -> bool:
    if _TAILWIND_VARIANT_RE.match(token) or _TAILWIND_UTILITY_RE.match(token):
        return True
    return bool(allow_standalone and _TAILWIND_STANDALONE_RE.match(token))


def _find_tailwind_classes_in_html(html_source: str) -> list[str]:
    hits: list[str] = []
    for m in re.finditer(r'\bclass\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', html_source):
        raw = m.group(1) if m.group(1) is not None else (m.group(2) or "")
        for tok in raw.split():
            if _is_tailwind_utility(tok, allow_standalone=True):
                hits.append(tok)
    return hits


def _find_tailwind_classes_in_js(js_path: Path) -> list[str]:
    src = js_path.read_text(encoding="utf-8")
    clean = re.sub(r"//.*?$|/\*.*?\*/", "", src, flags=re.M | re.S)
    hits: list[str] = []

    for s in re.findall(r'"([^"\n]*)"|\'([^\'\n]*)\'|`([^`]*)`', clean):
        raw = s[0] if s[0] != "" else (s[1] if s[1] != "" else s[2])
        unwrapped = re.sub(r"\$\{|\}", " ", raw)
        for tok in re.split(r'[\s="\',?()]+', unwrapped):
            if tok and _is_tailwind_utility(tok, allow_standalone=False):
                hits.append(tok)

    class_ctx_re = re.compile(
        r'\bclass\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|`([^`]*)`)'
        r'|\bclassName\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|`([^`]*)`)'
        r'|\bclassList\.(?:add|remove|toggle|replace|contains)\(([^)]+)\)'
        r'|\.setAttribute\(\s*["\']class["\']\s*,\s*([^)]+)\)'
    )
    for m in class_ctx_re.finditer(clean):
        raw = next((g for g in m.groups() if g is not None), "")
        unwrapped = re.sub(r"\$\{|\}", " ", raw)
        for tok in re.split(r'[\s="\',:?()]+', unwrapped):
            if tok and _is_tailwind_utility(tok, allow_standalone=True):
                hits.append(tok)

    return sorted(set(hits))


def test_zero_tailwind_utilities_and_no_dark_important_overrides():
    """Zero Tailwind utility classes, zero @layer legacy / tailwind generator refs, zero non-exempt !important."""
    html_tw = _find_tailwind_classes_in_html(HTML)
    assert not html_tw, f"Tailwind utilities found in client/index.html: {sorted(set(html_tw))}"

    for js_path in JS_FILES:
        js_tw = _find_tailwind_classes_in_js(js_path)
        assert not js_tw, f"Tailwind utilities found in {js_path.relative_to(ROOT)}: {js_tw}"

    clean_css = _strip_css_comments(CSS)
    order_match = re.search(r"(?:^|[;\s}])@layer\s+([^;{]+);", clean_css)
    assert order_match, "Expected top-level @layer order statement in client/assets/app.css"
    layer_order = [name.strip() for name in order_match.group(1).split(",") if name.strip()]
    assert layer_order == [
        "reset",
        "tokens",
        "layout",
        "components",
        "charts",
        "dialogs",
        "accessibility",
    ], f"Unexpected @layer cascade order: {layer_order}"
    assert "legacy" not in layer_order, "@layer legacy must be purged from cascade order"
    assert not _extract_layer_blocks(CSS, "legacy"), "@layer legacy { ... } block must not exist"
    assert "@layer legacy" not in CSS
    assert "GENERATED TAILWIND UTILITIES" not in CSS

    for head, body, at_stack in _iter_css_rules(clean_css):
        if _DARK_SELECTOR_RE.search(head):
            assert not _IMPORTANT_RE.search(body), f"Dark selector rule {head!r} must not use !important"
        in_exempt_layer = any(re.match(r"^@layer\s+(?:reset|accessibility)\b", at) for at in at_stack)
        if not in_exempt_layer:
            assert not _IMPORTANT_RE.search(body), (
                f"Rule {head!r} in {at_stack} outside @layer reset/@layer accessibility must not use !important"
            )

    legacy_script = ROOT / "scripts" / "sync_tailwind_utilities.py"
    assert not legacy_script.exists(), "scripts/sync_tailwind_utilities.py must be deleted"

    needle = "sync_tailwind_" + "utilities"
    this_file = Path(__file__).resolve()
    active_roots = [ROOT / "src", ROOT / "client", ROOT / "scripts", ROOT / "tests"]
    active_files = [ROOT / "Dockerfile", ROOT / "docker-compose.yml", ROOT / "pyproject.toml"]
    ref_hits: list[str] = []
    for base in active_roots:
        if not base.exists():
            continue
        for p in base.rglob("*"):
            if not p.is_file() or "__pycache__" in p.parts or p.suffix == ".pyc" or p.resolve() == this_file:
                continue
            if needle in p.read_text(encoding="utf-8", errors="ignore"):
                ref_hits.append(str(p.relative_to(ROOT)))
    for p in active_files:
        if p.exists() and needle in p.read_text(encoding="utf-8", errors="ignore"):
            ref_hits.append(str(p.relative_to(ROOT)))
    assert not ref_hits, f"Active code references to {needle} found: {ref_hits}"


def test_asset_cache_version_parity():
    """CACHE_NAME version in service-worker.js must match every ?v=N URL across HTML, SW, app.js, and all 10 js/*.js modules."""
    cache_match = re.search(r'\bCACHE_NAME\s*=\s*["\']pwa-heizung-v(\d+)["\']', SW)
    assert cache_match, 'CACHE_NAME = "pwa-heizung-v<N>" missing in client/service-worker.js'
    cache_ver = cache_match.group(1)
    assert cache_ver == "37", f"Expected pwa-heizung-v37, found v{cache_ver}"

    static_match = re.search(r"\bSTATIC_ASSETS\s*=\s*\[([^\]]*)\]", SW, flags=re.S)
    assert static_match, "STATIC_ASSETS array missing in client/service-worker.js"
    static_assets = set(re.findall(r'["\']([^"\']+)["\']', static_match.group(1)))

    js_modules = sorted((CLIENT / "assets" / "js").glob("*.js"))
    assert len(js_modules) == 10, f"Expected 10 JS modules in client/assets/js/, found {len(js_modules)}"

    required_assets = {
        "/",
        "/index.html",
        "/manifest.json",
        f"/assets/app.css?v={cache_ver}",
        f"/assets/app.js?v={cache_ver}",
        f"/assets/theme-init.js?v={cache_ver}",
        "/assets/vendor/uPlot.min.css",
        "/assets/vendor/uPlot.iife.min.js",
        *(f"/assets/js/{p.name}?v={cache_ver}" for p in js_modules),
    }
    missing_sw = sorted(required_assets - static_assets)
    assert not missing_sw, f"Missing required assets in service-worker.js STATIC_ASSETS: {missing_sw}"

    assert (CLIENT / "assets" / "vendor" / "uPlot.min.css").exists()
    assert (CLIENT / "assets" / "vendor" / "uPlot.iife.min.js").exists()

    versioned_files = [
        CLIENT / "index.html",
        CLIENT / "service-worker.js",
        CLIENT / "assets" / "theme-init.js",
        *JS_FILES,
    ]
    for path in versioned_files:
        text = path.read_text(encoding="utf-8")
        found_versions = re.findall(r"\?v=(\d+)", text)
        if path in (CLIENT / "index.html", CLIENT / "service-worker.js", CLIENT / "assets" / "app.js"):
            assert found_versions, f"Expected ?v={cache_ver} references in {path.relative_to(ROOT)}"
        bad = [v for v in found_versions if v != cache_ver]
        assert not bad, f"Cache version drift in {path.relative_to(ROOT)}: expected ?v={cache_ver}, found {bad}"

    assert f'href="/assets/app.css?v={cache_ver}"' in HTML
    assert f'src="/assets/theme-init.js?v={cache_ver}"' in HTML
    assert f'src="/assets/app.js?v={cache_ver}"' in HTML
    assert 'href="/assets/vendor/uPlot.min.css"' in HTML
    assert 'src="/assets/vendor/uPlot.iife.min.js"' in HTML
    assert not re.search(r'<script\b[^>]*\bsrc\s*=\s*["\']https?://', HTML, re.I)
    assert not re.search(r'<link\b[^>]*\bhref\s*=\s*["\']https?://', HTML, re.I)

    for js_path in JS_FILES:
        src = js_path.read_text(encoding="utf-8")
        for imp_match in re.finditer(r'from\s+["\'](\.[^"\']+)["\']', src):
            spec = imp_match.group(1)
            assert spec.endswith(f"?v={cache_ver}"), (
                f"ES module import {spec!r} in {js_path.relative_to(ROOT)} must end with ?v={cache_ver}"
            )


def test_ios_standalone_top_padding_token():
    """Single --ios-standalone-top-extra token + @media (display-mode: standalone) drives header/main/pull/toast offsets."""
    clean_css = _strip_css_comments(CSS)

    token_match = re.search(
        r"--ios-standalone-top-extra\s*:\s*([0-9]+(?:\.[0-9]+)?)(rem|em|px)\s*;",
        clean_css,
    )
    assert token_match, "--ios-standalone-top-extra token missing or invalid in app.css"
    assert float(token_match.group(1)) > 0, "--ios-standalone-top-extra must be > 0"
    assert re.search(r"--header-top-extra\s*:\s*[^;]+;", clean_css), "--header-top-extra default missing in app.css"

    standalone_blocks = _extract_at_blocks(
        CSS, re.compile(r"^@media\s*\(\s*display-mode\s*:\s*standalone\s*\)$")
    )
    assert standalone_blocks, "@media (display-mode: standalone) block missing in app.css"
    standalone_rules = [
        body
        for blk in standalone_blocks
        for head, body, _ in _iter_css_rules(blk)
        if any(re.sub(r"\s+", "", sel) == ":root" for sel in _split_selector_list(head))
    ]
    assert any(
        re.search(r"--header-top-extra\s*:\s*var\(\s*--ios-standalone-top-extra\s*\)", body)
        for body in standalone_rules
    ), "@media (display-mode: standalone) must assign --header-top-extra: var(--ios-standalone-top-extra) on :root"

    rules = _iter_css_rules(clean_css)

    def has_safe_top_offset(target_selectors: set[str], prop_regex: str) -> bool:
        for head, body, at_stack in rules:
            if any("min-width" in at for at in at_stack):
                continue
            sels = {re.sub(r"\s+", "", sel) for sel in _split_selector_list(head)}
            if sels & target_selectors:
                for decl_match in re.finditer(prop_regex, body):
                    val = decl_match.group(0)
                    if "env(safe-area-inset-top" in val and re.search(r"var\(\s*--header-top-extra\s*\)", val):
                        return True
        return False

    assert has_safe_top_offset({".mobile-header", "header.mobile-header"}, r"(?:^|[;\s])padding-top\s*:[^;]+;"), (
        ".mobile-header must apply padding-top using env(safe-area-inset-top) + var(--header-top-extra)"
    )
    assert has_safe_top_offset({".main-content", "main.main-content"}, r"(?:^|[;\s])padding(?:-top)?\s*:[^;]+;"), (
        ".main-content must apply top padding using env(safe-area-inset-top) + var(--header-top-extra)"
    )
    assert has_safe_top_offset({".pull-refresh-indicator", "#pull-refresh-indicator"}, r"(?:^|[;\s])top\s*:[^;]+;"), (
        ".pull-refresh-indicator must apply top offset using env(safe-area-inset-top) + var(--header-top-extra)"
    )
    assert has_safe_top_offset({".toast", "#app-toast"}, r"(?:^|[;\s])top\s*:[^;]+;"), (
        ".toast / #app-toast must apply top offset using env(safe-area-inset-top) + var(--header-top-extra)"
    )

    assert re.search(r'<header\b[^>]*\bclass="[^"]*\bmobile-header\b', HTML)
    assert re.search(r'<main\b[^>]*\bclass="[^"]*\bmain-content\b', HTML)
    assert re.search(
        r'<div\b(?=[^>]*\bid="pull-refresh-indicator")(?=[^>]*\bclass="[^"]*\bpull-refresh-indicator\b)[^>]*>',
        HTML,
    )
    assert re.search(
        r'<div\b(?=[^>]*\bid="app-toast")(?=[^>]*\bclass="[^"]*\btoast\b)[^>]*>',
        HTML,
    )


def test_two_layer_liquid_glass_guard():
    """Two-Layer Liquid Glass model: backdrop-filter is allowed only on functional chrome, never on content surfaces."""
    content_classes = {
        "card",
        "widget",
        "kpi-mini-card",
        "status-strip",
        "inset-list",
        "data-table-wrap",
        "pull-refresh-indicator",
    }
    forbidden_selector_re = re.compile(
        r"(?:^|[\s,>+~(.:])(?:\.(?:"
        + "|".join(sorted(content_classes))
        + r")|#pull-refresh-indicator)(?=$|[\s,.:#\[>+~)])"
    )
    allowed_chrome_selectors = {
        ".glass-chrome",
        ".toast",
        "#app-toast",
        "dialog.app-dialog::backdrop",
        ".app-dialog::backdrop",
    }

    rules = _iter_css_rules(_strip_css_comments(CSS))
    active_glass_selectors: set[str] = set()

    for head, body, _ in rules:
        decls = re.findall(r"(?:-webkit-)?backdrop-filter\s*:\s*([^;]+)", body, flags=re.I)
        if not decls:
            continue
        active_vals = [
            re.sub(r"!\s*important\b", "", val, flags=re.I).strip().lower()
            for val in decls
        ]
        if all(val == "none" for val in active_vals):
            continue
        for sel in _split_selector_list(head):
            norm = re.sub(r"\s+", "", sel)
            assert not forbidden_selector_re.search(sel), (
                f"Content component selector {sel!r} must never use active backdrop-filter: {active_vals}"
            )
            assert norm in allowed_chrome_selectors, (
                f"Unexpected selector {sel!r} carrying backdrop-filter ({active_vals}); "
                f"only functional chrome {sorted(allowed_chrome_selectors)} is permitted"
            )
            active_glass_selectors.add(norm)

    assert ".glass-chrome" in active_glass_selectors
    assert ".toast" in active_glass_selectors
    assert "dialog.app-dialog::backdrop" in active_glass_selectors

    glass_tags = re.findall(
        r"""<([a-zA-Z0-9-]+)\b([^>]*\bclass\s*=\s*(?:"[^"]*\bglass-chrome\b[^"]*"|'[^']*\bglass-chrome\b[^']*')[^>]*)>""",
        HTML,
    )
    assert len(glass_tags) == 3, f"Expected exactly 3 .glass-chrome containers (sidebar, header, tab-bar), found {len(glass_tags)}"
    allowed_chrome_classes = {"desktop-sidebar", "mobile-header", "mobile-tab-bar"}
    seen_chrome_classes: set[str] = set()
    for tag_name, attrs in glass_tags:
        cls_m = re.search(r'\bclass\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', attrs)
        raw_cls = (cls_m.group(1) if cls_m.group(1) is not None else cls_m.group(2)) if cls_m else ""
        classes = set(raw_cls.split())
        assert not (classes & content_classes), f"<{tag_name}> mixes .glass-chrome with content class {classes & content_classes}"
        matched = classes & allowed_chrome_classes
        assert matched, f"<{tag_name}> with .glass-chrome must be one of {sorted(allowed_chrome_classes)}, got {classes}"
        seen_chrome_classes.update(matched)
    assert seen_chrome_classes == allowed_chrome_classes
    assert "glass-chrome" not in JS, "JS must not dynamically attach .glass-chrome to runtime elements"


def test_dialog_overscroll_and_accessibility_guards():
    """Dialogs must center, set closedby='any', contain overscroll, and @layer accessibility must enforce contrast/motion guards."""
    dialogs_layers = _extract_layer_blocks(CSS, "dialogs")
    assert dialogs_layers, "@layer dialogs missing in client/assets/app.css"
    dialog_rules = [
        (head, body, at_stack)
        for layer_body in dialogs_layers
        for head, body, at_stack in _iter_css_rules(layer_body)
    ]

    centered_bodies = [
        body
        for head, body, at_stack in dialog_rules
        if not at_stack
        and any(re.sub(r"\s+", "", sel) in {"dialog.app-dialog", ".app-dialog"} for sel in _split_selector_list(head))
    ]
    assert centered_bodies, "dialog.app-dialog / .app-dialog rule missing in @layer dialogs"
    assert any(re.search(r"\bmargin\s*:\s*auto\b", body) for body in centered_bodies), (
        "dialog.app-dialog must define margin: auto so modal dialogs stay centered"
    )

    modal_bodies = [
        body
        for head, body, _ in dialog_rules
        if any(re.sub(r"\s+", "", sel) in {"dialog.app-dialog:modal", ".app-dialog:modal"} for sel in _split_selector_list(head))
    ]
    assert modal_bodies, "dialog.app-dialog:modal rule missing in @layer dialogs"
    assert any(re.search(r"\boverscroll-behavior\s*:\s*contain\b", body) for body in modal_bodies), (
        "dialog.app-dialog:modal must declare overscroll-behavior: contain"
    )

    backdrop_bodies = [
        body
        for head, body, _ in dialog_rules
        if any(re.sub(r"\s+", "", sel) in {"dialog.app-dialog::backdrop", ".app-dialog::backdrop"} for sel in _split_selector_list(head))
    ]
    assert backdrop_bodies, "dialog.app-dialog::backdrop rule missing in @layer dialogs"
    assert any(re.search(r"\boverflow\s*:\s*hidden\b", body) for body in backdrop_bodies), (
        "dialog.app-dialog::backdrop must declare overflow: hidden"
    )
    assert any(re.search(r"\boverscroll-behavior\s*:\s*contain\b", body) for body in backdrop_bodies), (
        "dialog.app-dialog::backdrop must declare overscroll-behavior: contain"
    )

    dialog_attrs = re.findall(r"<dialog\b([^>]*)>", HTML)
    assert len(dialog_attrs) >= 4, f"Expected at least 4 <dialog> elements in index.html, found {len(dialog_attrs)}"
    for attrs in dialog_attrs:
        cls_match = re.search(r'\bclass\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', attrs)
        classes = (cls_match.group(1) or cls_match.group(2)).split() if cls_match else []
        assert "app-dialog" in classes, f"<dialog {attrs.strip()}> must carry .app-dialog"
        assert re.search(r'\bclosedby\s*=\s*(?:"any"|\'any\')', attrs), (
            f'<dialog {attrs.strip()}> must declare closedby="any"'
        )

    a11y_layers = _extract_layer_blocks(CSS, "accessibility")
    assert a11y_layers, "@layer accessibility missing in client/assets/app.css"
    a11y_css = "\n".join(a11y_layers)

    contrast_blocks = _extract_at_blocks(a11y_css, re.compile(r"^@media\s*\(\s*prefers-contrast\s*:\s*more\s*\)$"))
    assert contrast_blocks, "@media (prefers-contrast: more) missing in @layer accessibility"
    contrast_css = "\n".join(contrast_blocks)
    assert "backdrop-filter: none" in contrast_css and "var(--surface-1)" in contrast_css

    forced_blocks = _extract_at_blocks(a11y_css, re.compile(r"^@media\s*\(\s*forced-colors\s*:\s*active\s*\)$"))
    assert forced_blocks, "@media (forced-colors: active) missing in @layer accessibility"
    forced_css = "\n".join(forced_blocks)
    assert "CanvasText" in forced_css and "forced-color-adjust: auto" in forced_css

    motion_blocks = _extract_at_blocks(a11y_css, re.compile(r"^@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)$"))
    assert motion_blocks, "@media (prefers-reduced-motion: reduce) missing in @layer accessibility"
    motion_css = "\n".join(motion_blocks)
    assert "animation-duration" in motion_css and "transition-duration" in motion_css


def test_efficiency_card_uses_only_css_theme_variables():
    """ADR 0006: #ana-efficiency-card markup, .eff-* CSS rules, and efficiency renderer use canonical var(--...) tokens only."""
    cond_pos = HTML.find('id="ana-condensing-card"')
    eff_pos = HTML.find('id="ana-efficiency-card"')
    wem_pos = HTML.find("<!-- Historical & Live WEM")
    assert cond_pos != -1 and eff_pos != -1 and wem_pos != -1
    assert cond_pos < eff_pos < wem_pos, "#ana-efficiency-card must sit after #ana-condensing-card and before WEM archive"

    eff_html = HTML[eff_pos:wem_pos]
    assert not _COLOR_LITERAL_RE.search(eff_html), "Hardcoded color literal found in #ana-efficiency-card HTML"

    eff_css_start = CSS.find("/* === Heiz-Effizienz-Index (ADR 0006) === */")
    eff_css_end = CSS.find("/* === /Heiz-Effizienz-Index === */")
    assert eff_css_start != -1 and eff_css_end != -1 and eff_css_start < eff_css_end
    eff_css = CSS[eff_css_start:eff_css_end]
    assert not _COLOR_LITERAL_RE.search(eff_css), "Hardcoded color literal found in .eff-* CSS block"
    for token in ("var(--surface-1)", "var(--text-primary)", "var(--accent)"):
        assert token in eff_css, f"Missing canonical token {token} in .eff-* CSS block"
    assert "var(--label-" not in eff_css and "var(--border-subtle)" not in eff_css

    analytics_js = (CLIENT / "assets" / "js" / "analytics.js").read_text(encoding="utf-8")
    eff_js_start = analytics_js.find("function fmtEffComma")
    assert eff_js_start != -1
    eff_js = analytics_js[eff_js_start:]
    assert not _COLOR_LITERAL_RE.search(eff_js), "Hardcoded color literal found in Heating Efficiency JS renderer"
    for token in ("var(--accent)", "var(--warn)", "var(--heat)", "var(--text-primary)"):
        assert token in eff_js, f"Missing canonical token {token} in Heating Efficiency JS renderer"
    assert "var(--label-" not in eff_js and "var(--border-subtle)" not in eff_js


def test_dial_and_curve_webkit_safe_gradients():
    """Dial and heating curve SVGs must use explicit hex stop-color gradients synced via JS (WebKit-safe R1)."""
    for el_id in (
        "tempGaugeThumb",
        "tempGaugeGhostDot",
        "tempGaugeArc",
        "tempGaugeGhostArc",
        "dialThermalGrad",
        "dialGradCool",
        "dialGradWarm",
        "dialGradHot",
        "curveGradient",
        "curveGradTop",
        "curveGradBot",
    ):
        assert f'id="{el_id}"' in HTML, f'Missing id="{el_id}" in client/index.html'

    assert re.search(
        r'<linearGradient\b(?=[^>]*\bid="dialThermalGrad")(?=[^>]*\bgradientUnits="userSpaceOnUse")[^>]*>',
        HTML,
    ), "#dialThermalGrad must declare gradientUnits='userSpaceOnUse'"
    assert 'fill="url(#curveGradient)"' in HTML

    for stop_id in ("dialGradCool", "dialGradWarm", "dialGradHot", "curveGradTop", "curveGradBot"):
        stop_match = re.search(rf'<stop\b[^>]*\bid="{stop_id}"[^>]*>', HTML)
        assert stop_match, f"Missing <stop id='{stop_id}'> in client/index.html"
        stop_tag = stop_match.group(0)
        assert re.search(r'\bstop-color="#[0-9a-fA-F]{6}"', stop_tag), (
            f"<{stop_id}> must define an explicit hex stop-color attribute (not CSS var())"
        )
        assert "var(--" not in stop_tag, f"<{stop_id}> must not use var(--...) in SVG <stop>"

    curve_js = (CLIENT / "assets" / "js" / "curve.js").read_text(encoding="utf-8")
    for symbol in (
        "tempGaugeThumb",
        "tempGaugeGhostDot",
        "dialGradCool",
        "dialGradWarm",
        "dialGradHot",
        "curveGradTop",
        "curveGradBot",
        "syncDialGradient",
        "syncCurveGradient",
    ):
        assert symbol in curve_js, f"Missing {symbol!r} in client/assets/js/curve.js"
    assert '.setAttribute("stop-color"' in curve_js
    assert not re.search(r'setAttribute\(\s*["\']stop-color["\']\s*,\s*["\']var\(', curve_js)

    app_js = (CLIENT / "assets" / "app.js").read_text(encoding="utf-8")
    assert "registerThemeListener(syncDialGradient)" in app_js
    assert "registerThemeListener(renderHeatingCurve)" in app_js


def test_collect_css_selectors_handles_comments_statements_and_nested_at_rules():
    """CSS selector collector ignores comments/statements and recurses into @layer/@media/@container/@supports."""
    sample = """
    @layer reset, legacy, tokens, layout, components, charts, dialogs, accessibility;
    @import url("ignored.css");
    /* comment with fake { .fake-selector { color: red; } } and ; */
    @layer /* inline comment */ legacy {
      @supports (display: grid) {
        @media (min-width: 640px) {
          @container (min-width: 300px) {
            .nested-ok,
            .visually-hidden:where(:not(:focus-within, :active)),
            .escaped\\:cls\\,part {
              content: "/* not a comment */ { } ;";
            }
          }
        }
      }
    }
    @keyframes spin-ignore {
      from { transform: rotate(0deg); }
      to { transform: rotate(360deg); }
    }
    """
    collected = _collect_css_selectors(sample)
    assert ".nested-ok" in collected
    assert ".visually-hidden:where(:not(:focus-within,:active))" in collected
    assert ".escaped\\:cls\\2cpart" in collected
    assert ".fake-selector" not in collected
    assert "from" not in collected
    assert "to" not in collected
