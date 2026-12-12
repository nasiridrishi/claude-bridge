from ccbridge.redact import cap, clean, redact


def test_redacts_common_secrets():
    text = (
        "key sk-ant-api03-abcdefghijklmnop and ghp_abcdefghijklmnopqrstuvwxyz0123 "
        "AKIAABCDEFGHIJKLMNOP password=hunter2 api_key: 'zzz'"
    )
    out = redact(text)
    for secret in ("sk-ant-api03", "ghp_abc", "AKIAABCD", "hunter2", "zzz"):
        assert secret not in out
    assert "password=[REDACTED]" in out


def test_private_key_block():
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----"
    assert "MIIabc" not in redact(f"x {pem} y")


def test_cap_and_clean():
    assert cap("a" * 10, 5).startswith("aaaaa\n[... 5 more")
    assert clean(None) == ""
    assert clean("ok") == "ok"
