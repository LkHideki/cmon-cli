import time

import pytest

import cmon


class Vault:
    """In-memory stand-in for the OS keyring."""

    def __init__(self, entries=None):
        self.entries = dict(entries or {})

    def get_password(self, service, account):
        return self.entries.get((service, account))

    def delete_password(self, service, account):
        del self.entries[(service, account)]

    def get_keyring(self):
        return type("Backend", (), {"name": "test vault"})()


class Resp:
    def __init__(self, status, body=None):
        self.status_code, self._body, self.headers = status, body or {}, {}

    def json(self):
        return self._body

    def raise_for_status(self):
        pass


@pytest.fixture
def auth(home, monkeypatch):
    monkeypatch.delenv("CLAUDE_OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(cmon, "LEGACY_PURGED", str(home / ".cmon" / ".legacy-chain-purged"))
    vault = Vault()
    monkeypatch.setattr(cmon, "_keyring", lambda: vault)
    creds = {"accessToken": "cc-1", "refreshToken": "cc-refresh", "expiresAt": int((time.time() + 3600) * 1000)}
    monkeypatch.setattr(cmon, "_claude_code_cred", lambda: dict(creds))
    calls = []

    class Session:
        trust_env = False

        def get(self, url, timeout, headers):
            calls.append(("GET", headers["Authorization"]))
            return responses.pop(0)

        def post(self, *a, **k):  # any refresh attempt would land here
            calls.append(("POST", a))
            raise AssertionError("cmon must never POST to the OAuth token endpoint")

    responses = []
    monkeypatch.setattr(cmon, "_session", Session)
    return vault, creds, calls, responses


def test_expired_claude_code_token_fails_fast_without_refresh(auth):
    _vault, creds, calls, _ = auth
    creds["expiresAt"] = int((time.time() - 60) * 1000)
    with pytest.raises(cmon.FetchError, match="renews the next time Claude Code runs"):
        cmon.fetch(retries=3)
    assert calls == []  # no usage call with a dead token, and no refresh POST


def test_401_rereads_claude_code_once_without_spending_a_retry(auth, monkeypatch):
    _vault, creds, calls, responses = auth
    responses += [Resp(401), Resp(200, {"limits": []})]
    original = cmon._claude_code_cred
    state = {"n": 0}

    def renewed():
        state["n"] += 1
        blob = original()
        if state["n"] > 1:  # Claude Code renewed its own login in the meantime
            blob["accessToken"] = "cc-2"
        return blob

    monkeypatch.setattr(cmon, "_claude_code_cred", renewed)
    assert cmon.fetch(retries=1) == {"limits": []}
    assert calls == [("GET", "Bearer cc-1"), ("GET", "Bearer cc-2")]


@pytest.fixture
def renewal(auth, monkeypatch):
    """A 'claude -p' that renews Claude Code's login as soon as it starts."""
    _vault, creds, _calls, _ = auth
    spawned = []

    class Proc:
        def poll(self):
            return 0

    def popen(cmd, **kw):
        spawned.append((cmd, kw))
        if renewal_works:
            creds.update(accessToken="cc-2", expiresAt=int((time.time() + 3600) * 1000))
        return Proc()

    renewal_works = [True]
    monkeypatch.setattr(cmon, "_claude_bin", lambda: "/bin/claude")
    monkeypatch.setattr(cmon.subprocess, "Popen", popen)
    return spawned, renewal_works


def test_expired_token_is_renewed_through_claude(auth, renewal):
    _vault, creds, calls, responses = auth
    creds["expiresAt"] = int((time.time() - 60) * 1000)
    responses += [Resp(200, {"limits": []})]
    assert cmon.fetch(retries=1) == {"limits": []}
    assert calls == [("GET", "Bearer cc-2")]
    (cmd, kw), = renewal[0]
    assert cmd[-1] == "keepalive" and kw["start_new_session"] is True


def test_rejected_token_is_renewed_through_claude(auth, renewal):
    _vault, _creds, calls, responses = auth
    responses += [Resp(401), Resp(200, {"limits": []})]
    assert cmon.fetch(retries=1) == {"limits": []}
    assert calls == [("GET", "Bearer cc-1"), ("GET", "Bearer cc-2")]
    assert len(renewal[0]) == 1


def test_failed_renewal_is_not_repeated_until_the_cooldown(auth, renewal, monkeypatch):
    _vault, creds, calls, _ = auth
    spawned, works = renewal
    works.clear()
    creds["expiresAt"] = int((time.time() - 60) * 1000)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    for wait in (5, 0.05, 0):  # the menu bar and collect keep asking
        with pytest.raises(cmon.FetchError, match="keepalive.log"):
            cmon.fetch(retries=1, renew_wait=wait)
    assert len(spawned) == 1 and calls == []

    old = time.time() - cmon.RENEW_RETRY_S - 1
    cmon.os.utime(cmon.RENEW_STAMP, (old, old))
    works.append(True)
    assert cmon.get_token(5) == (cmon.CC_SOURCE, "cc-2")
    assert len(spawned) == 2


def test_renewal_counts_as_the_keepalive_ping(auth, renewal):
    _vault, creds, _calls, _ = auth
    cmon._write_config({"keepalive": "on"})
    creds["expiresAt"] = int((time.time() - 60) * 1000)
    cmon.get_token(5)
    cmon._keepalive_check([("session", "Current session", 0.0, None, False)])
    assert len(renewal[0]) == 1


def test_doctor_does_not_renew(auth, renewal):
    _vault, creds, _calls, _ = auth
    creds["expiresAt"] = int((time.time() - 60) * 1000)
    assert cmon._doctor_api(offline=False)["status"] == "fail"
    assert renewal[0] == []


def test_401_with_unchanged_token_reports_source(auth):
    _vault, _creds, calls, responses = auth
    responses += [Resp(401)]
    with pytest.raises(cmon.FetchError, match="Claude Code credentials was rejected"):
        cmon.fetch(retries=3)
    assert len(calls) == 1


def test_legacy_refresh_chain_is_purged_once(auth):
    vault, _creds, _calls, _ = auth
    vault.entries[(cmon.SERVICE, cmon.LEGACY_AUTO_ACCOUNT)] = '{"refreshToken": "old"}'
    assert cmon._resolve_token()[:2] == (cmon.CC_SOURCE, "cc-1")
    assert (cmon.SERVICE, cmon.LEGACY_AUTO_ACCOUNT) not in vault.entries
    assert cmon.os.path.exists(cmon.LEGACY_PURGED)


def test_no_refresh_code_path_remains():
    src = open(cmon.__file__, encoding="utf-8").read()
    assert "oauth/token" not in src and "grant_type" not in src
