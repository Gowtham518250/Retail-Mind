"""Spoken quantities must be recognised in every supported billing language."""
from decimal import Decimal

import pytest

import inventory
from voice_billing_core import canonical_unit, spoken_numbers


ONE_TO_TEN = {
    'hi': 'एक दो तीन चार पांच छह सात आठ नौ दस',
    'te': 'ఒకటి రెండు మూడు నాలుగు ఐదు ఆరు ఏడు ఎనిమిది తొమ్మిది పది',
    'ta': 'ஒன்று இரண்டு மூன்று நான்கு ஐந்து ஆறு ஏழு எட்டு ஒன்பது பத்து',
    'kn': 'ಒಂದು ಎರಡು ಮೂರು ನಾಲ್ಕು ಐದು ಆರು ಏಳು ಎಂಟು ಒಂಬತ್ತು ಹತ್ತು',
    'ml': 'ഒന്ന് രണ്ട് മൂന്ന് നാല് അഞ്ച് ആറ് ഏഴ് എട്ട് ഒമ്പത് പത്ത്',
    'mr': 'एक दोन तीन चार पाच सहा सात आठ नऊ दहा',
    'bn': 'এক দুই তিন চার পাঁচ ছয় সাত আট নয় দশ',
    'gu': 'એક બે ત્રણ ચાર પાંચ છ સાત આઠ નવ દસ',
    'pa': 'ਇੱਕ ਦੋ ਤਿੰਨ ਚਾਰ ਪੰਜ ਛੇ ਸੱਤ ਅੱਠ ਨੌਂ ਦਸ',
    'or': 'ଏକ ଦୁଇ ତିନି ଚାରି ପାଞ୍ଚ ଛଅ ସାତ ଆଠ ନଅ ଦଶ',
    'ur': 'ایک دو تین چار پانچ چھ سات آٹھ نو دس',
}
HALF_QUARTER = {
    'hi': ('आधा', 'पाव'), 'te': ('అర', 'పావు'), 'ta': ('அரை', 'கால்'),
    'kn': ('ಅರ್ಧ', 'ಕಾಲು'), 'ml': ('അര', 'കാൽ'), 'mr': ('अर्धा', 'पाव'),
    'bn': ('আধা', 'পোয়া'), 'gu': ('અડધો', 'પાવ'), 'pa': ('ਅੱਧਾ', 'ਪਾਈਆ'),
    'or': ('ଅଧ', 'ପାଏ'), 'ur': ('آدھا', 'پاؤ'),
}


def heard(text):
    return spoken_numbers(text, inventory._VOICE_BILLING_NUMBER_WORDS, inventory._VOICE_BILLING_SCALE_WORDS)


@pytest.mark.parametrize("language", ONE_TO_TEN)
def test_one_to_ten(language):
    for value, word in enumerate(ONE_TO_TEN[language].split(), 1):
        assert Decimal(value) in heard(word), word


@pytest.mark.parametrize("language", HALF_QUARTER)
def test_half_and_quarter(language):
    half, quarter = HALF_QUARTER[language]
    assert Decimal("0.5") in heard(half)
    assert Decimal("0.25") in heard(quarter)


UNITS = {
    'ta': ['கிராம்', 'கிலோ', 'லிட்டர்', 'மில்லி'],
    'kn': ['ಗ್ರಾಂ', 'ಕಿಲೋ ಕೆಜಿ', 'ಲೀಟರ್', 'ಮಿಲಿ'],
    'ml': ['ഗ്രാം', 'കിലോ', 'ലിറ്റർ', 'മില്ലി'],
    'bn': ['গ্রাম', 'কিলো কেজি', 'লিটার', 'মিলি'],
    'gu': ['ગ્રામ', 'કિલો', 'લિટર', 'મિલી'],
    'pa': ['ਗ੍ਰਾਮ', 'ਕਿਲੋ', 'ਲੀਟਰ', 'ਮਿਲੀ'],
    'or': ['ଗ୍ରାମ', 'କିଲୋ କେଜି', 'ଲିଟର', 'ମିଲି'],
    'ur': ['گرام', 'کلو', 'لیٹر', 'ملی'],
    'mr': ['ग्रॅम', 'किलो', 'लिटर', 'मिली'],
}


@pytest.mark.parametrize("language", UNITS)
def test_units_are_recognised(language):
    for words, dimension, factor in zip(
        UNITS[language], ("mass", "mass", "volume", "volume"), (1, 1000, 1000, 1)
    ):
        for word in words.split():
            unit = canonical_unit(word)
            assert unit and (unit.dimension, unit.factor) == (dimension, factor), word
