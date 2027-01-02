import pytest

from app.crawl.crawlers import aastocks_crawler
from tests.integration.conftest import _assert_success_shape, _summarize

pytestmark = [pytest.mark.live]


async def aastocks_crawler_run_success(source_config, page_crawler, stub_db):
    """A crawl of the live source gives at least one well-formed article."""
    crawler = aastocks_crawler.AAStocksCrawler(
        source_config=source_config, page_crawler=page_crawler, db=stub_db
    )

    result = await crawler.run()
    _summarize("AASTOCKS", result)

    assert len(result.successes) >= 1
    _assert_success_shape(result.successes[0], "aastocks.com")
