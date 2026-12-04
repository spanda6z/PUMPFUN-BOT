from bot import extract_ca


def test_extract_ca_from_plain_message():
    mint = "9Yihe6MfjYJd4w78CDYLFACkLDuYtomZWtynX7Ropump"
    assert extract_ca(mint) == mint


def test_extract_ca_from_message_with_surrounding_text():
    mint = "9Yihe6MfjYJd4w78CDYLFACkLDuYtomZWtynX7Ropump"
    assert extract_ca(f"Please track this token: {mint} thanks") == mint


def test_extract_ca_rejects_text_without_solana_address():
    assert extract_ca("hello, please track this coin") is None
