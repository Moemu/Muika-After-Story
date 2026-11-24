"""RSS 信息源、条目模型与 feed 解析。"""

from dataclasses import dataclass


@dataclass
class RSSSource:
    id: str
    name: str
    url: str
    language: str
    topics: list[str]
    digest: bool = False


@dataclass
class ParsedResult:
    title: str
    link: str
    published: str
    description: str


def parse_rss_feed(rss_content: bytes | str) -> list[ParsedResult]:
    """
    解析 RSS feed 内容，提取每条新闻的标题、链接、发布时间和描述信息。

    :param rss_content: RSS feed 的原始内容，可以是字节串或字符串。
    :return: 包含解析结果的列表，每个元素是一个 ParsedResult 对象
    """
    import feedparser

    feed = feedparser.parse(rss_content)
    items = []
    for entry in feed.entries:
        item = ParsedResult(
            title=entry.get("title", ""),  # type: ignore
            link=entry.get("link", ""),  # type: ignore
            published=entry.get("published", ""),  # type: ignore
            description=entry.get("description", ""),  # type: ignore
        )
        items.append(item)
    return items


RSS_SOURCES: dict[str, RSSSource] = {
    "hn": RSSSource(
        id="hn",
        name="Hacker News",
        url="https://news.ycombinator.com/rss",
        language="en",
        topics=["technology", "startup", "ai"],
    ),
    "mit_technology_review": RSSSource(
        id="mit_technology_review",
        name="MIT Technology Review",
        url="https://www.technologyreview.com/feed/",
        language="en",
        topics=["technology", "innovation", "ai"],
    ),
    "sspai": RSSSource(
        id="sspai",
        name="少数派",
        url="https://sspai.com/feed",
        language="zh",
        topics=["technology", "productivity", "lifestyle"],
    ),
    "arxiv_ai": RSSSource(
        id="arxiv_ai",
        name="arXiv cs.AI",
        url="http://export.arxiv.org/rss/cs.AI",
        language="en",
        topics=["ai", "research", "machine_learning"],
    ),
    "arxiv_cl": RSSSource(
        id="arxiv_cl",
        name="arXiv cs.CL",
        url="http://export.arxiv.org/rss/cs.CL",
        language="en",
        topics=["nlp", "llm", "research"],
    ),
    "baidu": RSSSource(
        id="baidu",
        name="百度实时热点",
        url="https://rss.aishort.top/?type=baidu",
        language="zh",
        topics=["news", "trending"],
    ),
    "guokr": RSSSource(
        id="guokr",
        name="果壳网(奇思妙想)",
        url="https://rss.aishort.top/?type=guokr",
        language="zh",
        topics=["science", "technology", "culture"],
        digest=True,
    ),
}
