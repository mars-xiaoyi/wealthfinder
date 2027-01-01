from unittest import mock

import pytest

from app.common import text_utils


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param("  hello  ", "hello", id="edges_stripped"),
        pytest.param("a  b\r\n\tc", "a b c", id="internal_whitespace_collapsed"),
        pytest.param("ＡＢＣ１２３", "ABC123", id="fullwidth_to_halfwidth"),
        pytest.param("騰訊 ABC ", "騰訊 ABC", id="chinese_kept"),
        pytest.param("", "", id="empty"),
        pytest.param("   \n\t  ", "", id="whitespace_only"),
    ],
)
def normalise_success(text, expected):
    assert text_utils.normalise(text) == expected


def normalise_normalisation_failed():
    """A failing normalisation returns the input unchanged."""
    with mock.patch(
        "app.common.text_utils.unicodedata.normalize", side_effect=ValueError()
    ):
        assert text_utils.normalise(" ＡＢＣ ") == " ＡＢＣ "


def compute_hash_success():
    assert (
        text_utils.compute_hash("騰訊控股業績公告")
        == "0f3d5e1b2de64e312d466f5d517c6a49f7d8faa4fc1fad670bb7aace0db8885e"
    )
