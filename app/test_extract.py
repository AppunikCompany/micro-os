"""python app/test_extract.py -- readable extraction on crafted + live HTML."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from extract import extract  # noqa: E402

fails = 0
def check(ok, m):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {m}"); fails += 0 if ok else 1

HTML = """<!doctype html><html><head>
<title>Widget Guide</title>
<meta property="og:title" content="The Complete Widget Guide">
<meta name="author" content="Dana Lee">
</head><body>
<header class="site-header"><nav><a href="/home">Home</a><a href="/pricing">Pricing</a></nav></header>
<aside class="sidebar"><a href="/promo">Buy now cheap widgets discount sale</a></aside>
<article>
  <h1>The Complete Widget Guide</h1>
  <p>Widgets are small components that do one thing well. This paragraph is long
     enough to count as real content and should appear in the extracted output.</p>
  <h2>Choosing a widget</h2>
  <p>Pick a widget based on <a href="/specs">its specs</a> and your <em>actual</em> needs,
     not on <strong>marketing</strong>. Measure twice.</p>
  <ul><li>Durability</li><li>Weight</li><li>Price</li></ul>
  <table><tr><th>Model</th><th>Weight</th></tr><tr><td>A1</td><td>40g</td></tr></table>
  <pre><code>widget --install</code></pre>
</article>
<footer class="site-footer"><p>Copyright 2026. All rights reserved. Terms. Privacy.</p></footer>
</body></html>"""

r = extract(HTML, base_url="https://ex.com/guide")
check(r["title"] == "The Complete Widget Guide", f"title from og:title ({r['title']})")
check(r["byline"] == "Dana Lee", "byline from meta author")
check(r["main_found"], "a main content block was located")
md = r["markdown"]
check("# The Complete Widget Guide" in md, "h1 rendered")
check("## Choosing a widget" in md, "h2 rendered")
check("small components" in md, "article paragraph kept")
check("*actual*" in md and "**marketing**" in md, "inline emphasis/strong rendered")
check("[its specs](https://ex.com/specs)" in md, "links resolved to absolute in markdown")
check("- Durability" in md and "- Price" in md, "list rendered")
check("| Model | Weight |" in md and "| A1 | 40g |" in md, "table rendered")
check("```" in md and "widget --install" in md, "code block rendered")
check("Buy now cheap widgets" not in md, "promo sidebar excluded")
check("Home" not in md and "Pricing" not in md.split("Choosing")[0], "nav links not in body content")
check("All rights reserved" not in md, "footer boilerplate excluded")
# links list still captures navigation (agents may want to follow)
hrefs = [l["href"] for l in r["links"]]
check("https://ex.com/pricing" in hrefs and "https://ex.com/specs" in hrefs, "links list captures nav + body links")

# ---- graceful on junk ----
empty = extract("<html><body></body></html>", "https://x.com")
check(empty["markdown"] == "" and not empty["main_found"], "empty body -> empty markdown, main_found False")
check(extract("", "")["title"] == "", "empty html doesn't crash")

print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
