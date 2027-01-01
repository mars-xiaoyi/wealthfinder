import pytest

from app.crawl.parsers import html_parser


def extract_body_auto_success():
    html = (
        "<html><body><article><h1>騰訊公布第三季業績</h1>"
        "<p>騰訊控股今日公布截至九月底止第三季業績，收入按年增長百分之十五，"
        "純利按年上升百分之二十。</p>"
        "<p>公司表示，遊戲及廣告業務表現強勁，帶動整體盈利增長。</p>"
        "</article></body></html>"
    )

    body = html_parser.extract_body_auto(html)

    assert body == (
        "騰訊公布第三季業績\n"
        "騰訊控股今日公布截至九月底止第三季業績，收入按年增長百分之十五，"
        "純利按年上升百分之二十。\n"
        "公司表示，遊戲及廣告業務表現強勁，帶動整體盈利增長。"
    )


@pytest.mark.parametrize(
    "html",
    [
        pytest.param("", id="empty_html"),
        pytest.param("<html><body></body></html>", id="empty_body"),
    ],
)
def extract_body_auto_no_content(html):
    assert html_parser.extract_body_auto(html) is None


def extract_body_css_success():
    """Only the first element the selector matches is returned; its paragraphs are
    stripped and joined with one space."""
    html = (
        '<html><body><div class="newscon">首頁</div><div class="content">'
        "<p> 騰訊公布業績 </p><p>收入按年增長</p></div>"
        '<div class="content">相關新聞</div></body></html>'
    )

    body = html_parser.extract_body_css(html, ".content")

    assert body == "騰訊公布業績 收入按年增長"


def extract_body_css_no_match():
    html = "<html><body><div>騰訊公布業績</div></body></html>"

    assert html_parser.extract_body_css(html, ".newscon") is None


def extract_body_css_empty_element():
    html = '<html><body><div class="newscon"> <p>  </p> </div></body></html>'

    assert html_parser.extract_body_css(html, ".newscon") is None
