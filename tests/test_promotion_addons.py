from bot import valid_promotion_url


def test_promotion_url_requires_https_and_hostname():
    assert valid_promotion_url("https://example.com/project")
    assert not valid_promotion_url("http://example.com")
    assert not valid_promotion_url("javascript:alert(1)")
    assert not valid_promotion_url("https://localhost/path")
    assert not valid_promotion_url("https://127.0.0.1/admin")
    assert not valid_promotion_url("https://10.0.0.2/internal")
    assert not valid_promotion_url("https://example")


def test_promotion_url_rejects_common_shorteners_and_userinfo():
    assert not valid_promotion_url("https://bit.ly/example")
    assert not valid_promotion_url("https://tinyurl.com/example")
    assert not valid_promotion_url("https://user:pass@example.com/path")
    assert not valid_promotion_url("https://example.com/" + "x" * 510)
