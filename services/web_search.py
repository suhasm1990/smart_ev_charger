"""Web search without an API key, through the ddgs package (DuckDuckGo, Bing, Brave and others)."""
RESULTS = 5
TIMEOUT_S = 10


def search(query: str) -> list[dict]:
    """The top results as title, url and a short text."""
    from ddgs import DDGS  # imported here so a failed install only breaks web search
    return [{"title": r["title"], "url": r["href"], "text": r["body"]}
            for r in DDGS(timeout=TIMEOUT_S).text(query, max_results=RESULTS)]
