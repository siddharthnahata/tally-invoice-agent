from decimal import Decimal

import pytest

from tia.words import tokenize, words_to_amount, words_to_paise


@pytest.mark.parametrize("text,amount", [
    # Tally-style e-invoice wording
    ("INR Twenty Seven Thousand Eight Hundred Ninety Six Only", "27896.00"),
    ("Indian Rupee Twenty Two Thousand Nine Hundred Thirty Four Only", "22934.00"),
    ("INR One Thousand Three Hundred Twenty Eight and Forty paise Only", "1328.40"),
    ("Amount Chargeable (in words) INR Five Thousand Twenty Three Only", "5023.00"),
    # Indian scale words
    ("Rupees Thirteen Lakh Ninety Six Thousand Eight Hundred Ninety Six Only", "1396896.00"),
    ("Rupees Thirteen Lakhs Nineteen Thousand Two Hundred Seventy Four and Sixty One Paise", "1319274.61"),
    ("One Crore Twenty Lakh Five", "12000005.00"),
    ("Two Crores Fifty Lacs Only", "25000000.00"),
    ("Ten Lac", "1000000.00"),
    ("Twelve Million", "12000000.00"),
    # paise variants
    ("Rupees Seven Hundred Sixty Six and Forty Paise Only", "766.40"),
    ("Rs. Seven Hundred Sixty Six and Paise Forty Only", "766.40"),
    ("Seven Hundred Sixty Six Rupees Forty Paise", "766.40"),
    ("One Thousand Rupees & Five Paise Only", "1000.05"),
    ("Forty Paise Only", "0.40"),
    ("Rupees Zero Only", "0.00"),
    # British 'and' inside a number
    ("One Hundred and Twenty Five Rupees and Fifty Paise", "125.50"),
    ("Two Thousand and Five Only", "2005.00"),
    ("Fifteen Hundred", "1500.00"),
    # OCR merges and misspellings
    ("TwentySevenThousandEightHundredNinetySix", "27896.00"),
    ("twentyseventhousandeighthundredninetysixonly", "27896.00"),
    ("INRTwentySevenThousand Only", "27000.00"),
    ("Twenty Seven Thousend Elght Hundred Ninety Slx Oniy", "27896.00"),
    ("One Thousand Three Hundred Twenty Eightand Forty Palse", "1328.40"),
    ("Fourty Thousnad", "40000.00"),
    ("Twenty Sevem Thousand", "27000.00"),  # fuzzy match
    # trailing text after 'only' is ignored
    ("INR Five Hundred Only E. & O.E.", "500.00"),
])
def test_words_to_amount(text, amount):
    assert words_to_amount(text) == Decimal(amount)


@pytest.mark.parametrize("text", [
    None,
    "",
    "Only",
    "Amount chargeable in words",
    "Twenty Thirty",              # two tens in a row
    "Five Six Hundred",           # two units in a row
    "Twelve Five",                # unit after teen
    "Twenty Hundred",             # hundred after tens
    "Hundred Rupees",             # hundred with nothing before it
    "Five Hundred Hundred",
    "One Thousand One Lakh",      # scales must descend
    "Thousand",                   # scale with nothing before it
    "Five Xqzt Hundred",          # unreadable word between number words
    "Ten Thousand Forty Paise",   # cannot tell rupees from paise without a separator
    "Ten and One Hundred Paise",  # paise > 99
    "Ten and Paise Lakh",
    "Zero Five",
])
def test_words_unreadable_returns_none(text):
    assert words_to_amount(text) is None


def test_words_to_paise():
    assert words_to_paise("INR One Thousand Three Hundred Twenty Eight and Forty paise Only") == 132840
    assert words_to_paise("nonsense") is None


def test_tokenize_marks_unknown_words():
    assert tokenize("Twenty Xqzt") == ["twenty", "?xqzt"]
    assert tokenize("Rs. Lakhs") == ["rupees", "lakh"]
