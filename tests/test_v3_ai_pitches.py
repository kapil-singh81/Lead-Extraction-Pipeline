from core import v4_outreach


def test_load_gemini_api_keys_dedupes_all_env_sources(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEYS", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    for idx in range(1, 10):
        monkeypatch.delenv(f"GEMINI_API_KEY_{idx}", raising=False)

    monkeypatch.setenv("GEMINI_API_KEYS", "secret-alpha, secret-beta, secret-alpha")
    monkeypatch.setenv("GEMINI_API_KEY", "secret-gamma")
    monkeypatch.setenv("GEMINI_API_KEY_1", "secret-beta")
    monkeypatch.setenv("GEMINI_API_KEY_2", "secret-delta")

    cfg = {"v4_outreach": {"api_keys_env": "GEMINI_API_KEYS", "api_key_env": "GEMINI_API_KEY"}}
    keys = v4_outreach.load_gemini_api_keys(cfg)
    assert keys == ["secret-alpha", "secret-beta", "secret-gamma", "secret-delta"]
