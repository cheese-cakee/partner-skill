from billing import apply_discount


def test_one_percent_discount():
    assert apply_discount(10000, 100) == 9900
