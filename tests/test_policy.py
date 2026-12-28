from policy import check_url, is_blocked_channel, load_policy, sanitize_url


def test_clean_https_hls_allowed():
    decision = check_url("https://example.com/live/channel/index.m3u8")
    assert decision.allowed
    assert decision.code == "ok"


def test_tokenized_url_rejected():
    decision = check_url("https://cdn.example.com/live/index.m3u8?e=1779283749&u=78be6644-0a65-48ec-81a4-089ac65a2619&token=abc123")
    assert not decision.allowed
    assert decision.code == "tokenized_url"


def test_signed_expiry_pair_rejected_without_token_word():
    decision = check_url("https://cdn.example.com/live/index.m3u8?e=1893456000&u=78be6644-0a65-48ec-81a4-089ac65a2619")
    assert not decision.allowed


def test_raw_ip_rejected():
    assert check_url("http://198.195.239.50:8095/StarPlus/index.m3u8").code in {"ip_host", "blocked_port"}


def test_ncare_panel_host_rejected():
    decision = check_url("https://app.ncare.live/c3VydmVyX8RpbEU9Mi8xNy8yMDE0GIDU6RgzQ6NTAgdEoaeFzbF92YWxIZTO0U0ezN1IzMyfvcGVM/index.m3u8")
    assert not decision.allowed


def test_panel_port_path_rejected():
    decision = check_url("https://example.com/movie/8080/index.m3u8")
    assert not decision.allowed


def test_credentials_in_url_rejected():
    assert not check_url("https://user:pass@example.com/live.m3u8").allowed


def test_non_http_schemes_rejected():
    assert not check_url("rtsp://example.com/stream").allowed
    assert not check_url("udp://239.0.0.1:1234").allowed
    assert not check_url("file:///etc/passwd").allowed


def test_fast_platform_opaque_paths_allowed_but_panel_tokens_not():
    # FAST platforms legitimately use long opaque identifiers.
    fast = check_url("https://95cedebd.wurl.com/master/f36d25e7e52f1ba8d7e56eb859c636563214f541/Vml6aW9fRklGQVBsdXNFbmdsaXNoX0hMUw/playlist.m3u8")
    assert fast.allowed
    opaque = check_url("https://tvsen6.aynaott.com/6xyZ3N4oHv2KBJdB6W4p/index.m3u8")
    assert not opaque.allowed


def test_pay_tv_channel_names_blocked():
    policy = load_policy()
    for name in ("Star Plus", "Sony MAX", "Zee TV", "Cartoon Network", "Discovery Channel", "Eurosport", "Fox Sports 2", "T Sports"):
        blocked, code, _reason = is_blocked_channel({"name": name}, policy)
        assert blocked, name
        assert code == "blocked_channel"


def test_upstream_blocklist_honoured():
    policy = load_policy()
    blocked, code, _ = is_blocked_channel(
        {"name": "Some Channel", "tvg_id": "BlockedChannel.us"},
        policy,
        {"BlockedChannel.us": "dmca"},
    )
    assert blocked and code == "upstream_blocklist"


def test_sanitize_url_redacts_secrets():
    cleaned = sanitize_url("https://cdn.example.com/live/aBcDeFgHiJkLmNoP1234/index.m3u8?token=SECRET&other=1")
    assert "SECRET" not in cleaned
    assert "token=REDACTED" in cleaned
