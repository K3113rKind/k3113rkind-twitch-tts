from app.endcheck import last_word_ok, words


def test_cut_endings_fail():
    assert not last_word_ok("danke", "dank")
    assert not last_word_ok("mausakrobat", "mausakro")
    assert not last_word_ok("vorlese", "vorles")


def test_complete_or_spelling_variants_pass():
    assert last_word_ok("danke", "danke")
    assert last_word_ok("vorlese", "vorlese")
    assert last_word_ok("mausakrobat", "mausakrobat")


def test_words():
    assert words("Okay. Danke!") == ["okay", "danke"]
    assert words("Grüße, Jürgen") == ["grüße", "jürgen"]


def test_whisper_adds_ending_is_ok():
    assert last_word_ok("vorlese", "vorlesen")
    assert not last_word_ok("vorlesen", "vorlese")
