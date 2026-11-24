"""网页原始内容获取与正文提取。"""

from aiohttp import ClientSession

from muika.config import mas_config


async def fetch_web_content(link: str) -> bytes:
    """
    直接从链接获取网页内容的原始字节数据。
    """
    async with ClientSession() as session:
        async with session.get(link, proxy=mas_config.proxy) as response:
            return await response.read()


async def extract_web_content(url: str) -> str:
    """
    从指定 URL 获取网页内容，并使用 trafilatura 提取纯文本内容。
    """
    import trafilatura

    html = await fetch_web_content(url)
    content = trafilatura.extract(html)
    return content if content else ""
