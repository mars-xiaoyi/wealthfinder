import pytest

from app.common.stock import Stock


@pytest.mark.parametrize(
    ("company_name_zh", "company_name"),
    [
        pytest.param("騰訊控股", "騰訊控股", id="chinese_name"),
        pytest.param("", "TENCENT", id="no_chinese_name"),
    ],
)
def company_name_success(company_name_zh, company_name):
    assert Stock("00700", "HKEX", company_name_zh, "TENCENT").company_name == company_name
