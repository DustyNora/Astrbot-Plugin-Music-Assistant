"""网易云 eapi 加密与解析辅助函数的离线测试。"""

from __future__ import annotations

from core.netease_crypto import aes_ecb_encrypt, encrypt_eapi_params, parse_cookie_header


def test_aes_ecb_matches_fips_vector() -> None:
    key = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    plain = bytes.fromhex("00112233445566778899aabbccddeeff")
    cipher = aes_ecb_encrypt(plain, key).hex()
    # FIPS-197 的标准密文块；末尾多出的块是 PKCS7 填充，不影响首块
    assert cipher.startswith("69c4e0d86a7b0430d8cdb78070b4c55a")


def test_encrypt_params_is_deterministic_and_hex() -> None:
    url = "https://interface3.music.163.com/eapi/song/enhance/player/url/v1"
    payload = {"ids": ["123"], "level": "dolby", "encodeType": "mp4"}
    first = encrypt_eapi_params(url, payload)
    second = encrypt_eapi_params(url, payload)
    assert first == second
    assert len(first) % 32 == 0
    assert all(char in "0123456789abcdef" for char in first)


def test_parse_cookie_header() -> None:
    assert parse_cookie_header("MUSIC_U=abc; os=pc\nosver=1") == {
        "MUSIC_U": "abc",
        "os": "pc",
        "osver": "1",
    }
