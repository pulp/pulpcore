from pulpcore.app.encryption import load_fernet

STANDARD_KEY = b"hPCIFQV/upbvPRsEpgS7W32XdFA2EQgXnMtyNAekebQ=\n"
URLSAFE_KEY = b"hPCIFQV_upbvPRsEpgS7W32XdFA2EQgXnMtyNAekebQ="


def test_load_fernet_accepts_standard_base64_alphabet():
    token = load_fernet(URLSAFE_KEY).encrypt(b"test")
    assert load_fernet(STANDARD_KEY).decrypt(token) == b"test"
