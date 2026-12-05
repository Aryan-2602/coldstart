from coldstart.verify import check

S = {"contact@haizelabs.com", "@deadco.io"}
SENT = {"matt@inferact.ai"}

def v(e, use_dns=False):
    return check(e, S, SENT, use_dns)

def test_valid_passes():
    r = v("henry@judgmentlabs.ai")
    assert r["verdict"] == "SEND"

def test_bad_syntax():
    for e in ["bad..x@foo.com", "nope", "a@b", ".a@b.com"]:
        assert v(e)["verdict"] == "REJECT", e

def test_typo_domain():
    assert v("jane@gmial.com")["reasons"] == ["typo_domain->gmail.com"]

def test_disposable():
    assert v("x@mailinator.com")["reasons"] == ["disposable"]

def test_suppressed_email_and_domain():
    assert v("contact@haizelabs.com")["verdict"] == "REJECT"
    assert v("anyone@deadco.io")["verdict"] == "REJECT"

def test_already_contacted_case_insensitive():
    assert v("Matt@Inferact.ai")["reasons"] == ["already_contacted"]

def test_role_address_is_flag_not_reject():
    r = v("careers@buildq.ai")
    assert r["verdict"] == "SEND" and "role_address" in r["reasons"]
