"""URL corpus for the MicroOS web-compatibility probe.

Categories reflect what an agent actually gets pointed at. Keep them balanced:
an over-weighted 'docs' bucket will make the no-JS web look far healthier
than it is. Add your own targets under CUSTOM.
"""

CORPUS: dict[str, list[str]] = {
    # Reference / content. Expected to be the strongest bucket.
    "reference": [
        "https://en.wikipedia.org/wiki/Operating_system",
        "https://developer.mozilla.org/en-US/docs/Web/HTTP",
        "https://docs.python.org/3/library/asyncio.html",
        "https://man7.org/linux/man-pages/man2/open.2.html",
        "https://www.rfc-editor.org/rfc/rfc9110.html",
        "https://pkg.go.dev/net/http",
        "https://doc.rust-lang.org/book/ch04-01-what-is-ownership.html",
        "https://www.postgresql.org/docs/current/sql-select.html",
        "https://kubernetes.io/docs/concepts/overview/",
        "https://nginx.org/en/docs/http/ngx_http_core_module.html",
        "https://curl.se/docs/manpage.html",
        "https://www.sqlite.org/lang_select.html",
        "https://tldp.org/LDP/abs/html/",
        "https://www.kernel.org/doc/html/latest/admin-guide/index.html",
        "https://arxiv.org/abs/1706.03762",
    ],
    # News / publishing. Paywalls and consent walls live here.
    "news": [
        "https://news.ycombinator.com/",
        "https://lobste.rs/",
        "https://www.bbc.com/news",
        "https://www.reuters.com/technology/",
        "https://apnews.com/hub/technology",
        "https://www.theguardian.com/international",
        "https://arstechnica.com/",
        "https://www.theverge.com/",
        "https://techcrunch.com/",
        "https://www.wsj.com/",
        "https://www.nytimes.com/",
        "https://www.economist.com/",
        "https://slashdot.org/",
        "https://www.phoronix.com/",
        "https://lwn.net/",
    ],
    # Forums / community. Discourse and Reddit are the interesting cases.
    "forum": [
        "https://stackoverflow.com/questions/tagged/c",
        "https://old.reddit.com/r/programming/",
        "https://www.reddit.com/r/programming/",
        "https://discuss.python.org/",
        "https://forum.qt.io/",
        "https://superuser.com/",
        "https://serverfault.com/",
        "https://news.ycombinator.com/item?id=1",
        "https://community.cloudflare.com/",
        "https://forums.freebsd.org/",
    ],
    # E-commerce. Product pages are usually SSR; carts usually are not.
    "ecommerce": [
        "https://www.amazon.com/dp/B08N5WRWNW",
        "https://www.ebay.com/b/Laptops/175672",
        "https://www.etsy.com/c/electronics-and-accessories",
        "https://www.newegg.com/p/pl?d=ssd",
        "https://www.bestbuy.com/site/searchpage.jsp?st=monitor",
        "https://www.walmart.com/browse/electronics/3944",
        "https://www.target.com/c/electronics/-/N-5xtg6",
        "https://www.ikea.com/us/en/cat/desks-20649/",
        "https://www.adafruit.com/category/17",
        "https://www.digikey.com/en/products/filter/resistors/52",
    ],
    # Government / civic. Forms, and often genuinely old HTML.
    "gov": [
        "https://www.irs.gov/forms-instructions",
        "https://www.gov.uk/browse/benefits",
        "https://www.ssa.gov/forms/",
        "https://www.usa.gov/",
        "https://travel.state.gov/content/travel/en/passports.html",
        "https://www.congress.gov/search?q=privacy",
        "https://ec.europa.eu/info/index_en",
        "https://www.canada.ca/en/services/taxes.html",
        "https://www.india.gov.in/",
        "https://www.federalregister.gov/documents/search?conditions%5Bterm%5D=ai",
    ],
    # SaaS marketing + login. Login pages are the auth-path canary.
    "saas_login": [
        "https://github.com/login",
        "https://gitlab.com/users/sign_in",
        "https://accounts.google.com/signin",
        "https://login.microsoftonline.com/",
        "https://app.slack.com/client",
        "https://www.notion.so/login",
        "https://linear.app/login",
        "https://app.asana.com/-/login",
        "https://vercel.com/login",
        "https://dashboard.stripe.com/login",
        "https://auth0.com/",
        "https://www.dropbox.com/login",
    ],
    # App-like SPAs. Expected to be the weakest bucket. This is the honest test.
    "spa": [
        "https://mail.google.com/",
        "https://x.com/explore",
        "https://www.linkedin.com/feed/",
        "https://web.whatsapp.com/",
        "https://www.figma.com/files",
        "https://trello.com/b/templates",
        "https://airtable.com/",
        "https://calendar.google.com/",
        "https://www.google.com/maps",
        "https://open.spotify.com/",
    ],
    # Developer infrastructure an agent is very likely to hit.
    "devinfra": [
        "https://github.com/torvalds/linux",
        "https://github.com/rust-lang/rust/issues",
        "https://pypi.org/project/requests/",
        "https://www.npmjs.com/package/express",
        "https://crates.io/crates/serde",
        "https://hub.docker.com/_/nginx",
        "https://status.github.com/",
        "https://registry.npmjs.org/express",
        "https://api.github.com/repos/torvalds/linux",
        "https://raw.githubusercontent.com/torvalds/linux/master/README",
    ],
    # Search. If these fail, agent workflows lose their entry point.
    "search": [
        "https://duckduckgo.com/html/?q=microkernel",
        "https://html.duckduckgo.com/html/?q=microkernel",
        "https://lite.duckduckgo.com/lite/?q=microkernel",
        "https://www.bing.com/search?q=microkernel",
        "https://www.google.com/search?q=microkernel",
        "https://search.marcia.cc/",
        "https://www.mojeek.com/search?q=microkernel",
        "https://search.brave.com/search?q=microkernel",
        "https://www.startpage.com/sp/search?query=microkernel",
        "https://wiby.me/?q=microkernel",
    ],
    # Known bot-defended origins. Isolates fingerprint blocking from JS need.
    "defended": [
        "https://www.cloudflare.com/",
        "https://www.ticketmaster.com/",
        "https://www.nike.com/w/mens-shoes-nik1zy7ok",
        "https://www.zillow.com/homes/",
        "https://www.indeed.com/jobs?q=engineer",
        "https://www.glassdoor.com/Job/index.htm",
        "https://www.expedia.com/Hotels",
        "https://www.booking.com/",
        "https://www.crunchbase.com/",
        "https://www.g2.com/categories/crm",
    ],
    "custom": [],
}


def flat() -> list[tuple[str, str]]:
    return [(cat, u) for cat, urls in CORPUS.items() for u in urls]
