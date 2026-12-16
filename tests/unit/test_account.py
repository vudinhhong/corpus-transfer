"""Account page, server settings for mail and Google sign-in, and the Google flow."""

import re
from urllib.parse import parse_qs, urlparse

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from corpus_transfer.web import google, mail  # noqa: E402

from .test_web import PW, _zip, app, login  # noqa: E402,F401

CID = "1234-abc.apps.googleusercontent.com"


def enable_google(adm, allow_new=False):
    data = {"csrf": adm.csrf, "client_id": CID, "client_secret": "GOCSPX-secret", "enabled": "1"}
    if allow_new:
        data["allow_new"] = "1"
    r = adm.post("/admin/settings/google", data=data, follow_redirects=False)
    assert r.status_code == 303, r.text


def google_flow(a, monkeypatch, email, name="Ann Example", next_="", invite=""):
    monkeypatch.setattr(google, "fetch_profile", lambda cid, sec, code, redir: (
        {"email": email, "name": name, "sub": "1"} if (cid, sec, code) == (CID, "GOCSPX-secret", "the-code")
        else pytest.fail("wrong client or code")))
    c = TestClient(a)
    q = "?invite=" + invite if invite else ("?next=" + next_ if next_ else "")
    r = c.get("/auth/google" + q, follow_redirects=False)
    assert r.status_code == 303
    url = urlparse(r.headers["location"])
    p = parse_qs(url.query)
    assert url.netloc == "accounts.google.com" and p["client_id"] == [CID]
    assert p["redirect_uri"][0].endswith("/auth/google/callback")
    r = c.get(f"/auth/google/callback?code=the-code&state={p['state'][0]}", follow_redirects=False)
    return c, r, p


def test_account_page_profile_and_password(app):  # noqa: F811
    c = login(app, "bob")
    page = c.get("/account").text
    assert "Current password" in page and 'value="bob"' in page
    assert "/account/password" not in c.get("/settings").text  # moved out of Settings
    side = c.get("/").text
    assert 'href="/account#password"' in side and "Sign out" in side

    r = c.post("/account/profile", data={"csrf": c.csrf, "username": "bobby", "full_name": "  Bob   Brown ",
                                         "email": "bob@x.org"}, follow_redirects=False)
    assert r.status_code == 303
    u = app.state.store.get_user(3)
    assert (u.username, u.full_name, u.email) == ("bobby", "Bob Brown", "bob@x.org")
    assert "Bob Brown" in c.get("/").text
    r = c.post("/account/profile", data={"csrf": c.csrf, "username": "alice", "full_name": ""})
    assert r.status_code == 400 and "taken" in r.text
    r = c.post("/account/password", data={"csrf": c.csrf, "current": PW, "new": "short", "new2": "short"})
    assert r.status_code == 400 and "10" in r.text
    r = c.post("/account/password", data={"csrf": c.csrf, "current": PW, "new": "a-new-password",
                                          "new2": "a-new-password"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/account")
    assert app.state.store.authenticate("bob@x.org", "a-new-password") is not None


def test_admin_mail_settings_replace_the_environment(app, monkeypatch, fix):  # noqa: F811
    monkeypatch.setenv("CT_SMTP_HOST", "env.smtp")
    sent = []
    monkeypatch.setattr(mail, "send", lambda cfg, to, subject, text, html=None, **kw: sent.append((cfg, to, text)))
    adm = login(app, "admin")
    assert "From environment" in adm.get("/admin/settings").text
    assert login(app, "bob").get("/admin/settings").status_code in (403, 404)

    bad = adm.post("/admin/settings/mail", data={"csrf": adm.csrf, "host": "smtp.x.org", "port": "99999"})
    assert bad.status_code == 400 and "port" in bad.text
    r = adm.post("/admin/settings/mail", data={"csrf": adm.csrf, "host": "smtp.x.org", "port": "465",
                                               "security": "ssl", "user": "me@x.org", "password": "p@ss",
                                               "sender": ""}, follow_redirects=False)
    assert r.status_code == 303
    st = app.state.store
    assert st.secret("smtp_password") == "p@ss" and "p@ss" not in str(st.setting("smtp"))
    assert "p@ss" not in adm.get("/admin/settings").text

    adm.post("/admin/settings/mail/test", data={"csrf": adm.csrf, "to": "t@x.org"})
    cfg, to, _ = sent[-1]
    assert (cfg.host, cfg.real_port, cfg.security, cfg.password, to) == ("smtp.x.org", 465, "ssl", "p@ss", "t@x.org")

    # sharing uses the saved server, and the saved public address in the link
    adm.post("/admin/settings/address", data={"csrf": adm.csrf, "public_url": "https://ct.lab.org"})
    assert adm.post("/admin/settings/address", data={"csrf": adm.csrf, "public_url": "ftp://x"}).status_code == 400
    a = login(app, "alice")
    r = a.post("/datasets", data={"csrf": a.csrf, "name": "c", "format": "brat"},
               files={"data": ("c.zip", _zip(fix / "doc017" / "brat"))}, follow_redirects=False)
    ds = r.headers["location"].rsplit("/", 1)[1]
    assert "invitation was sent" in a.post(f"/datasets/{ds}/share", data={"csrf": a.csrf, "who": "n@uni.edu"}).text
    cfg, to, text = sent[-1]
    assert cfg.host == "smtp.x.org" and "https://ct.lab.org/invite/" in text

    # keeping the password when it is left empty; clearing the server goes back to the environment
    adm.post("/admin/settings/mail", data={"csrf": adm.csrf, "host": "smtp.y.org", "user": "me@x.org"})
    assert st.secret("smtp_password") == "p@ss"
    adm.post("/admin/settings/mail", data={"csrf": adm.csrf, "host": ""})
    assert st.setting("smtp") is None and st.secret("smtp_password") == ""


def test_google_button_only_when_enabled_and_complete(app):  # noqa: F811
    anon = TestClient(app)
    assert "Sign in with Google" not in anon.get("/login").text
    assert anon.get("/auth/google", follow_redirects=False).status_code == 404
    adm = login(app, "admin")
    r = adm.post("/admin/settings/google", data={"csrf": adm.csrf, "client_id": CID, "enabled": "1"})
    assert r.status_code == 400 and "secret" in r.text
    r = adm.post("/admin/settings/google", data={"csrf": adm.csrf, "client_id": "not-a-client", "enabled": "1"})
    assert r.status_code == 400
    enable_google(adm)
    assert "Sign in with Google" in anon.get("/login").text
    assert "GOCSPX-secret" not in adm.get("/admin/settings").text
    adm.post("/admin/settings/google", data={"csrf": adm.csrf, "client_id": CID})  # turned off, secret kept
    assert "Sign in with Google" not in anon.get("/login").text and app.state.store.secret("google_secret")


def test_google_sign_in_by_email(app, monkeypatch):  # noqa: F811
    st = app.state.store
    st.set_email(2, "alice@gmail.com")
    enable_google(login(app, "admin"))

    c, r, _ = google_flow(app, monkeypatch, "Alice@Gmail.com", next_="/datasets")
    assert r.status_code == 303 and r.headers["location"] == "/datasets"
    assert "Ann Example" in c.get("/").text and st.get_user(2).full_name == "Ann Example"

    _, r, _ = google_flow(app, monkeypatch, "stranger@gmail.com")
    assert r.status_code == 403 and "No account uses this Google email" in r.text
    st.set_disabled(2, True)
    _, r, _ = google_flow(app, monkeypatch, "alice@gmail.com")
    assert r.status_code == 403 and "disabled" in r.text
    _, r, _ = google_flow(app, monkeypatch, "x@gmail.com", next_="//evil.example")
    assert r.status_code == 403  # no account; the open redirect is checked below

    # forged or missing state
    c = TestClient(app)
    r = c.get("/auth/google/callback?code=the-code&state=forged")
    assert r.status_code == 400 and "expired" in r.text
    assert "cancelled" in c.get("/auth/google/callback?error=access_denied").text


def test_google_sign_in_activates_an_invited_account(app, monkeypatch, fix):  # noqa: F811
    monkeypatch.delenv("CT_SMTP_HOST", raising=False)
    st = app.state.store
    enable_google(login(app, "admin"))
    a = login(app, "alice")
    r = a.post("/datasets", data={"csrf": a.csrf, "name": "c", "format": "brat"},
               files={"data": ("c.zip", _zip(fix / "doc017" / "brat"))}, follow_redirects=False)
    ds = r.headers["location"].rsplit("/", 1)[1]
    page = a.post(f"/datasets/{ds}/share", data={"csrf": a.csrf, "who": "nguyen.van.a@gmail.com"}).text
    token = re.search(r"/invite/([\w-]+)", page).group(1)
    assert "Continue with Google" in TestClient(app).get(f"/invite/{token}").text

    c, r, p = google_flow(app, monkeypatch, "nguyen.van.a@gmail.com", "Nguyễn Văn A", invite=token)
    assert p["login_hint"] == ["nguyen.van.a@gmail.com"]
    assert r.status_code == 303 and r.headers["location"] == f"/datasets/{ds}"
    u = st.find_user_by_email("nguyen.van.a@gmail.com")
    assert u.active and u.username == "nguyen.van.a" and u.full_name == "Nguyễn Văn A" and not u.has_password
    assert c.get(f"/datasets/{ds}").status_code == 200
    assert st.invite(token) is None  # the link is used up
    page = c.get("/account").text
    assert "Set a password" in page and "Current password" not in page and 'data-modal="confirm-google"' in page
    assert 'id="set-password"' not in page  # not before confirming with Google
    c.csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    pw = {"csrf": c.csrf, "new": "now-with-pass", "new2": "now-with-pass"}
    r = c.post("/account/password", data=pw, follow_redirects=False)
    assert r.status_code == 403 and st.authenticate("nguyen.van.a", "now-with-pass") is None
    # the email, which Google uses to find the account, stays as it is without a password
    c.post("/account/profile", data={"csrf": c.csrf, "username": "nguyen.van.a", "email": "evil@gmail.com"})
    assert st.get_user(u.id).email == "nguyen.van.a@gmail.com"

    # another Google account does not count as a confirmation
    r = confirm(c, monkeypatch, "someone.else@gmail.com")
    assert r.headers["location"].startswith("/account?confirm_error=1")
    assert "not the one linked" in c.get(r.headers["location"]).text
    assert c.post("/account/password", data=pw, follow_redirects=False).status_code == 403

    r = confirm(c, monkeypatch, "Nguyen.Van.A@gmail.com")
    assert r.headers["location"] == "/account?set_password=1#password"
    page = c.get(r.headers["location"]).text
    assert 'id="set-password"' in page and "data-open" in page
    r = c.post("/account/password", data={**pw, "new2": "different-one"})
    assert r.status_code == 400 and "differ" in r.text
    r = c.post("/account/password", data=pw, follow_redirects=False)
    assert r.status_code == 303 and st.authenticate("nguyen.van.a", "now-with-pass") is not None


def confirm(c, monkeypatch, email):
    """The signed-in user goes through Google again (to set a first password)."""
    monkeypatch.setattr(google, "fetch_profile", lambda *a: {"email": email, "name": "X", "sub": "1"})
    r = c.get("/auth/google?confirm=1", follow_redirects=False)
    p = parse_qs(urlparse(r.headers["location"]).query)
    assert p["max_age"] == ["0"] and p["login_hint"] == ["nguyen.van.a@gmail.com"]
    return c.get(f"/auth/google/callback?code=c&state={p['state'][0]}", follow_redirects=False)


def test_google_may_create_accounts_when_allowed(app, monkeypatch):  # noqa: F811
    st = app.state.store
    st.create_user("ann", PW)
    enable_google(login(app, "admin"), allow_new=True)
    _, r, _ = google_flow(app, monkeypatch, "ann@uni.edu", next_="//evil.example")
    assert r.status_code == 303 and r.headers["location"] == "/"
    u = st.find_user_by_email("ann@uni.edu")
    assert u.username == "ann2" and u.full_name == "Ann Example" and u.active


def test_gmail_oauth_for_sending_mail(app, monkeypatch, fix):  # noqa: F811
    monkeypatch.delenv("CT_SMTP_HOST", raising=False)
    st = app.state.store
    adm = login(app, "admin")
    r = adm.post("/admin/settings/mail/gmail", data={"csrf": adm.csrf})
    assert r.status_code == 400 and "client ID and secret" in r.text
    # the client is enough: sign-in with Google can stay off
    adm.post("/admin/settings/google", data={"csrf": adm.csrf, "client_id": CID, "client_secret": "GOCSPX-secret"})
    assert "Sign in with Google" not in TestClient(app).get("/login").text

    # the browser follows the redirect after the form only if the page's CSP allows Google as a form target
    assert "form-action 'self' https://accounts.google.com;" in adm.get("/admin/settings").headers[
        "content-security-policy"]
    r = adm.post("/admin/settings/mail/gmail", data={"csrf": adm.csrf}, follow_redirects=False)
    p = parse_qs(urlparse(r.headers["location"]).query)
    assert google.GMAIL_SCOPE in p["scope"][0] and p["access_type"] == ["offline"] and "consent" in p["prompt"][0]
    monkeypatch.setattr(google, "fetch_mail_grant", lambda cid, sec, code, redir: {
        "email": "Lab.Mailer@gmail.com", "refresh_token": "1//refresh"})
    # another user cannot finish an administrator's connection
    bob = login(app, "bob")
    bob.cookies.set("ct_oauth", f"{p['state'][0]}|mail|/admin/settings", path="/auth/google")
    assert bob.get(f"/auth/google/callback?code=c&state={p['state'][0]}", follow_redirects=False).status_code in (
        403, 404)
    assert st.setting("gmail") is None
    r = adm.get(f"/auth/google/callback?code=c&state={p['state'][0]}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/admin/settings?msg=")
    assert st.setting("gmail")["email"] == "lab.mailer@gmail.com" and st.secret("gmail_refresh_token") == "1//refresh"
    page = adm.get("/admin/settings").text
    assert "Connected" in page and "lab.mailer@gmail.com" in page and "1//refresh" not in page

    sent = []
    monkeypatch.setattr(google, "gmail_send", lambda cid, sec, rt, raw: sent.append((cid, sec, rt, raw)))
    a = login(app, "alice")
    r = a.post("/datasets", data={"csrf": a.csrf, "name": "c", "format": "brat"},
               files={"data": ("c.zip", _zip(fix / "doc017" / "brat"))}, follow_redirects=False)
    ds = r.headers["location"].rsplit("/", 1)[1]
    assert "invitation was sent" in a.post(f"/datasets/{ds}/share", data={"csrf": a.csrf, "who": "z@uni.edu"}).text
    cid, sec, rt, raw = sent[-1]
    assert (cid, sec, rt) == (CID, "GOCSPX-secret", "1//refresh")
    assert b"To: z@uni.edu" in raw and b"lab.mailer@gmail.com" in raw and b"/invite/" in raw

    def revoked(*_a):
        raise google.GoogleError("invalid_grant")
    monkeypatch.setattr(google, "gmail_send", revoked)
    r = adm.post("/admin/settings/mail/test", data={"csrf": adm.csrf, "to": "t@x.org"})
    assert r.status_code == 502 and "invalid_grant" in r.text

    adm.post("/admin/settings/mail/gmail/disconnect", data={"csrf": adm.csrf})
    assert st.setting("gmail") is None and st.secret("gmail_refresh_token") == ""
    r = adm.get("/auth/google/callback?error=access_denied", follow_redirects=False)  # no cookie: login mode
    assert r.status_code == 404  # sign-in is off
