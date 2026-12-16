"""Public datasets, sharing with other users, and invitations by email."""

import re

import pytest

pytest.importorskip("fastapi")

from corpus_transfer.web import mail  # noqa: E402

from .test_web import PW, _zip, app, login, wait_job  # noqa: E402,F401

LS_XML = "doc017/labelstudio.xml"


def dataset(c, fix, name="corpus-a"):
    r = c.post("/datasets", data={"csrf": c.csrf, "name": name, "format": "brat"},
               files={"data": ("c.zip", _zip(fix / "doc017" / "brat"))}, follow_redirects=False)
    return r.headers["location"].rsplit("/", 1)[1]


def run_from(c, fix, ds_id):
    return c.post("/runs", data={"csrf": c.csrf, "dataset_id": ds_id, "target_format": "labelstudio"},
                  files={"target_schema": ("ls.xml", (fix / LS_XML).read_bytes())}, follow_redirects=False)


def pick(c, scope, q=""):
    return c.get(f"/datasets/pick?scope={scope}&q={q}").json()


def test_public_dataset_is_readable_by_everyone_but_changed_only_by_its_owner(app, fix):  # noqa: F811
    a, b = login(app, "alice"), login(app, "bob")
    ds = dataset(a, fix)
    assert b.get(f"/datasets/{ds}").status_code == 404 and pick(b, "public")["total"] == 0
    assert run_from(b, fix, ds).status_code == 404

    r = a.post(f"/datasets/{ds}/visibility", data={"csrf": a.csrf, "visibility": "public"}, follow_redirects=False)
    assert r.status_code == 303
    found = pick(b, "public", "corpus")
    assert found["total"] == 1 and found["items"][0]["owner_name"] == "alice" and not found["items"][0]["mine"]
    assert pick(b, "public", "nothing-like-it")["total"] == 0 and pick(a, "public")["total"] == 0  # not your own
    page = b.get(f"/datasets/{ds}").text
    assert "Public · by alice" in page and "/share" not in page and "/delete" not in page
    assert b.get(f"/datasets/{ds}/download").status_code == 200
    assert "corpus-a" in b.get("/datasets?scope=public").text

    j = wait_job(b, run_from(b, fix, ds).headers["location"])  # bob's run, from alice's files
    assert j["status"] == "done"
    for path, data in ((f"/datasets/{ds}/delete", {}), (f"/datasets/{ds}/edit", {"name": "x", "format": "brat"}),
                       (f"/datasets/{ds}/visibility", {"visibility": "private"}),
                       (f"/datasets/{ds}/share", {"who": "bob"}), (f"/datasets/{ds}/analyse", {})):
        assert b.post(path, data={**data, "csrf": b.csrf}, follow_redirects=False).status_code == 404, path

    a.post(f"/datasets/{ds}/visibility", data={"csrf": a.csrf, "visibility": "private"})
    assert b.get(f"/datasets/{ds}").status_code == 404
    assert a.post(f"/datasets/{ds}/visibility", data={"csrf": a.csrf, "visibility": "everyone"}).status_code == 400


def test_share_with_an_existing_user_by_name_or_email(app, fix):  # noqa: F811
    st = app.state.store
    st.set_email(3, "Bob@Example.org")
    a, b = login(app, "alice"), login(app, "bob")
    ds = dataset(a, fix)
    r = a.post(f"/datasets/{ds}/share", data={"csrf": a.csrf, "who": "bob@example.ORG"})
    assert "bob can now open this dataset" in r.text
    # the answer is drawn under the POST address: the page names its real one, and a reload of the old one works
    assert f'data-page-url="/datasets/{ds}?people=1"' in r.text
    again = a.get(f"/datasets/{ds}/share", follow_redirects=False)
    assert again.status_code == 303 and again.headers["location"] == f"/datasets/{ds}?people=1"
    assert [p["username"] for p in st.shares(ds)] == ["bob"]
    assert pick(b, "shared")["items"][0]["id"] == ds and "Shared with you by alice" in b.get(f"/datasets/{ds}").text
    assert "corpus-a" in b.get("/datasets?scope=shared").text and "corpus-a" not in b.get("/datasets").text
    assert run_from(b, fix, ds).status_code == 303

    assert "your own dataset" in a.post(f"/datasets/{ds}/share", data={"csrf": a.csrf, "who": "alice"}).text
    assert "No account has this user name" in a.post(f"/datasets/{ds}/share",
                                                     data={"csrf": a.csrf, "who": "nobody"}).text
    a.post(f"/datasets/{ds}/unshare/3", data={"csrf": a.csrf})
    assert b.get(f"/datasets/{ds}").status_code == 404 and st.get_user(3).active  # bob keeps his account

    a.post(f"/datasets/{ds}/share", data={"csrf": a.csrf, "who": "bob"})
    a.post(f"/datasets/{ds}/delete", data={"csrf": a.csrf})
    assert st.shares(ds) == [] and pick(b, "shared")["total"] == 0


def test_invitation_without_mail_server_shows_the_link(app, fix, monkeypatch):  # noqa: F811
    monkeypatch.delenv("CT_SMTP_HOST", raising=False)
    st = app.state.store
    a = login(app, "alice")
    ds = dataset(a, fix)
    page = a.post(f"/datasets/{ds}/share", data={"csrf": a.csrf, "who": "New.Person@uni.edu"}).text
    assert "new.person@uni.edu was invited" in page
    link = re.search(r'value="(http[^"]+/invite/[^"]+)"', page).group(1)
    token = link.rsplit("/", 1)[1]
    pending = st.find_user_by_email("new.person@uni.edu")
    assert pending and not pending.active
    assert "invited" in page and "new.person@uni.edu" in page
    # cannot sign in before the account is set up, whatever the password field holds
    from fastapi.testclient import TestClient

    n = TestClient(app)
    assert n.post("/login", data={"username": "new.person@uni.edu", "password": "!"}).status_code == 401

    form = n.get(f"/invite/{token}").text
    assert 'value="new.person@uni.edu" readonly disabled' in form and "alice" in form and "corpus-a" in form
    bad = n.post(f"/invite/{token}", data={"username": "newbie", "password": "x" * 12, "password2": "y" * 12})
    assert bad.status_code == 400 and "differ" in bad.text
    taken = n.post(f"/invite/{token}", data={"username": "bob", "password": PW, "password2": PW})
    assert taken.status_code == 400 and "taken" in taken.text
    r = n.post(f"/invite/{token}", data={"username": "newbie", "password": PW, "password2": PW,
                                         "email": "evil@x.org"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/datasets/{ds}"
    assert n.get(f"/datasets/{ds}").status_code == 200
    u = st.get_user(pending.id)
    assert u.active and u.username == "newbie" and u.email == "new.person@uni.edu"  # email not changed
    assert n.get(f"/invite/{token}").status_code == 410  # works once
    m = TestClient(app)
    assert m.post("/login", data={"username": "new.person@uni.edu", "password": PW},
                  follow_redirects=False).status_code == 303


def test_invitation_by_mail_and_cleanup(app, fix, monkeypatch):  # noqa: F811
    sent = []
    monkeypatch.setenv("CT_SMTP_HOST", "smtp.test")
    monkeypatch.setenv("CT_PUBLIC_URL", "https://ct.example.org/")
    headers = []
    monkeypatch.setattr(mail, "send", lambda cfg, to, subject, text, html=None, **kw:
                        sent.append((to, subject, text)) or headers.append((html, kw)))
    st = app.state.store
    st.set_email(2, "alice@uni.edu")
    a = login(app, "alice")
    ds = dataset(a, fix)
    page = a.post(f"/datasets/{ds}/share", data={"csrf": a.csrf, "who": "guest@uni.edu"}).text
    assert "An invitation was sent to guest@uni.edu" in page and "/invite/" not in page
    (to, subject, text), = sent
    assert to == "guest@uni.edu" and "corpus-a" in subject and "https://ct.example.org/invite/" in text
    # a full message: who sends it, what is shared, until when the link works, and why it came
    assert "alice (alice@uni.edu)" in text and "works until" in text and "You received this message" in text
    html, kw = headers[0]
    assert "Set up my account" in html and kw == {"sender_name": "alice via corpus-transfer",
                                                  "reply_to": "alice@uni.edu"}
    guest = st.find_user_by_email("guest@uni.edu")
    assert not guest.active and "Invited" in login(app, "admin").get("/admin").text

    # a second dataset for the same address: the same waiting account, a new link
    ds2 = dataset(a, fix, "corpus-b")
    a.post(f"/datasets/{ds2}/share", data={"csrf": a.csrf, "who": "guest@uni.edu"})
    assert len(sent) == 2 and st.find_user_by_email("guest@uni.edu").id == guest.id

    def failing(*_a, **_k):
        raise mail.MailError("connection refused")
    monkeypatch.setattr(mail, "send", failing)
    page = a.post(f"/datasets/{ds}/share", data={"csrf": a.csrf, "who": "other@uni.edu"}).text
    assert "could not be sent" in page and "https://ct.example.org/invite/" in page

    # removing the invited person from every dataset removes the waiting account and its links
    token = re.search(r"/invite/([\w-]+)", sent[0][2]).group(1)
    a.post(f"/datasets/{ds}/unshare/{guest.id}", data={"csrf": a.csrf})
    assert st.get_user(guest.id) is not None
    a.post(f"/datasets/{ds2}/unshare/{guest.id}", data={"csrf": a.csrf})
    assert st.get_user(guest.id) is None and st.invite(token) is None


def test_invitations_can_be_turned_off_and_are_limited(app, fix, monkeypatch):  # noqa: F811
    import corpus_transfer.web.app as web

    a = login(app, "alice")
    ds = dataset(a, fix)
    monkeypatch.setattr(web, "INVITES_PER_DAY", 2)
    for i in range(2):
        assert a.post(f"/datasets/{ds}/share", data={"csrf": a.csrf, "who": f"p{i}@uni.edu"}).status_code == 200
    assert a.post(f"/datasets/{ds}/share", data={"csrf": a.csrf, "who": "p9@uni.edu"}).status_code == 429
    monkeypatch.setattr(web, "INVITES", False)
    r = a.post(f"/datasets/{ds}/share", data={"csrf": a.csrf, "who": "p8@uni.edu"})
    assert r.status_code == 400 and "share only with people who already have an account" in r.text
    assert a.post(f"/invite/{'x' * 40}", data={"username": "z" * 5, "password": PW, "password2": PW}).status_code == 410


def test_picker_pages_and_email_settings(app, fix):  # noqa: F811
    st = app.state.store
    for i in range(45):
        st.add_dataset(2, f"ds{i:03d}", f"public set {i}", "brat", False, 10)
        st.set_visibility(2, f"ds{i:03d}", "public")
    b = login(app, "bob")
    p1, p3 = pick(b, "public"), b.get("/datasets/pick?scope=public&page=3").json()
    assert p1["total"] == 45 and len(p1["items"]) == 20 and p1["more"] and not p3["more"] and len(p3["items"]) == 5
    assert pick(b, "public", "set 4")["total"] == 6 and pick(b, "public", "%")["total"] == 0
    assert b.get("/datasets/pick?scope=all").status_code == 400
    page = b.get("/datasets?scope=public&page=2").text
    assert "Page 2 of 2" in page and "public set 19" in page
    assert b.get("/datasets/pick?scope=mine", headers={"cookie": ""}).status_code in (200, 401)

    prof = {"csrf": b.csrf, "username": "bob", "full_name": "Bob B."}
    r = b.post("/account/profile", data={**prof, "email": "bad"}, follow_redirects=True)
    assert "not a valid email" in r.text
    b.post("/account/profile", data={**prof, "email": "Bob@Uni.edu"})
    assert st.get_user(3).email == "bob@uni.edu"
    a = login(app, "alice")
    r = a.post("/account/profile", data={"csrf": a.csrf, "username": "alice", "email": "bob@uni.edu"},
               follow_redirects=True)
    assert "another account uses this email" in r.text


def test_list_shows_access_and_people_can_be_removed_from_the_page(app, fix):  # noqa: F811
    st = app.state.store
    a, b = login(app, "alice"), login(app, "bob")
    ds, other = dataset(a, fix), dataset(a, fix, "corpus-b")
    a.post(f"/datasets/{ds}/share", data={"csrf": a.csrf, "who": "bob"})
    a.post(f"/datasets/{other}/visibility", data={"csrf": a.csrf, "visibility": "public"})
    listing = a.get("/datasets").text
    assert "<th>Access</th>" in listing and 'title="Shared with bob"' in listing and "1 person" in listing
    assert "Public" in listing and "Private" not in listing

    page = a.get(f"/datasets/{ds}").text
    assert "People with access" in page and 'name="back" value="page"' in page
    r = a.post(f"/datasets/{ds}/unshare/3", data={"csrf": a.csrf, "back": "page"}, follow_redirects=False)
    assert r.headers["location"] == f"/datasets/{ds}?removed=bob"
    page = a.get(r.headers["location"]).text
    assert "bob can no longer open this dataset" in page and "People with access" not in page
    assert st.shares(ds) == [] and b.get(f"/datasets/{ds}").status_code == 404
    assert "Private" in a.get("/datasets").text


def test_someone_can_leave_a_shared_dataset(app, fix):  # noqa: F811
    st = app.state.store
    a, b = login(app, "alice"), login(app, "bob")
    ds = dataset(a, fix)
    a.post(f"/datasets/{ds}/share", data={"csrf": a.csrf, "who": "bob"})
    assert f"/datasets/{ds}/leave" in b.get(f"/datasets/{ds}").text
    assert f"/datasets/{ds}/leave" not in a.get(f"/datasets/{ds}").text
    assert a.post(f"/datasets/{ds}/leave", data={"csrf": a.csrf}).status_code == 400  # the owner cannot leave
    r = b.post(f"/datasets/{ds}/leave", data={"csrf": b.csrf}, follow_redirects=False)
    assert r.headers["location"] == "/datasets?scope=shared"
    assert st.shares(ds) == [] and b.get(f"/datasets/{ds}").status_code == 404 and st.get_user(3).active


def test_invitations_are_listed_resent_and_cancelled(app, fix, monkeypatch):  # noqa: F811
    sent = []
    monkeypatch.setenv("CT_SMTP_HOST", "smtp.test")
    monkeypatch.setattr(mail, "send", lambda cfg, to, subject, text, html=None, **kw: sent.append((to, text)))
    st = app.state.store
    a, b = login(app, "alice"), login(app, "bob")
    ds, ds2 = dataset(a, fix), dataset(a, fix, "corpus-b")
    a.post(f"/datasets/{ds}/share", data={"csrf": a.csrf, "who": "guest@uni.edu"})
    a.post(f"/datasets/{ds2}/share", data={"csrf": a.csrf, "who": "guest@uni.edu"})
    a.post(f"/datasets/{ds}/share", data={"csrf": a.csrf, "who": "bob"})  # an account: not an invitation
    guest = st.find_user_by_email("guest@uni.edu")
    first = re.search(r"/invite/([\w-]+)", sent[0][1]).group(1)

    tab = a.get("/datasets?scope=invites").text
    assert "Invitations <span class=\"count\">2</span>" in tab and tab.count("<b>guest@uni.edu</b>") == 2
    assert "corpus-b" in a.get("/datasets?scope=invites&q=CORPUS-B").text
    assert "No invitation matches" in a.get("/datasets?scope=invites&q=nobody").text
    assert "Invitations" not in b.get("/datasets").text  # bob invited no one
    page = a.get(f"/datasets/{ds}").text
    assert "link valid until" in page and "Cancel invitation" in page and f"/invites/{guest.id}/resend" in page

    # resending gives a new link and ends the old one
    r = a.post(f"/datasets/{ds}/invites/{guest.id}/resend", data={"csrf": a.csrf, "back": "list"})
    assert "An invitation was sent to guest@uni.edu" in r.text and len(sent) == 3
    second = re.search(r"/invite/([\w-]+)", sent[2][1]).group(1)
    assert st.invite(first) is None and st.invite(second) is not None
    assert b.post(f"/datasets/{ds}/invites/{guest.id}/resend", data={"csrf": b.csrf}).status_code == 404
    assert a.post(f"/datasets/{ds}/invites/3/resend", data={"csrf": a.csrf}).status_code == 404  # bob: no invite

    # cancelling one dataset's invitation: that link stops working, the other dataset's still waits
    r = a.post(f"/datasets/{ds}/unshare/{guest.id}", data={"csrf": a.csrf, "back": "list"}, follow_redirects=False)
    assert r.headers["location"] == "/datasets?scope=invites&cancelled=guest%40uni.edu"
    assert "The invitation to guest@uni.edu was cancelled" in a.get(r.headers["location"]).text
    assert st.invite(second) is None and st.get_user(guest.id) is not None
    assert [i["dataset_id"] for i in st.pending_invites(st.find_user("alice").id)] == [ds2]

    # an expired link shows as such and can be sent again
    with st.db() as c:
        c.execute("UPDATE invites SET expires_at=1")
    assert "link expired" in a.get(f"/datasets/{ds2}").text and "expired" in a.get("/datasets?scope=invites").text
    a.post(f"/datasets/{ds2}/invites/{guest.id}/resend", data={"csrf": a.csrf})
    assert st.invite(re.search(r"/invite/([\w-]+)", sent[-1][1]).group(1)) is not None


def test_admin_decides_whether_people_without_an_account_can_be_invited(app, fix, monkeypatch):  # noqa: F811
    monkeypatch.delenv("CT_SMTP_HOST", raising=False)
    st = app.state.store
    adm, a, _ = login(app, "admin"), login(app, "alice"), login(app, "bob")
    ds = dataset(a, fix)
    page = adm.get("/admin/settings").text
    assert "Let users invite people who have no account" in page and "Invitations on" in page and "CT_ALLOW_INVITES" in page
    assert a.post("/admin/settings/sharing", data={"csrf": a.csrf, "per_day": 5}).status_code == 404

    # sent while invitations are on
    page = a.post(f"/datasets/{ds}/share", data={"csrf": a.csrf, "who": "early@uni.edu"}).text
    token = re.search(r"/invite/([\w-]+)", page).group(1)
    waiting = st.find_user_by_email("early@uni.edu")

    r = adm.post("/admin/settings/sharing", data={"csrf": adm.csrf, "per_day": 5}, follow_redirects=False)
    assert r.status_code == 303 and st.setting("sharing") == {"invites": False, "per_day": 5}
    assert "Invitations off" in adm.get("/admin/settings").text
    assert "Only people who already have an account can be added" in a.get(f"/datasets/{ds}").text
    r = a.post(f"/datasets/{ds}/share", data={"csrf": a.csrf, "who": "late@uni.edu"})
    assert r.status_code == 400 and "No account uses late@uni.edu" in r.text
    assert st.find_user_by_email("late@uni.edu") is None
    assert "bob can now open" in a.post(f"/datasets/{ds}/share", data={"csrf": a.csrf, "who": "bob"}).text
    r = a.post(f"/datasets/{ds}/invites/{waiting.id}/resend", data={"csrf": a.csrf})
    assert "turned off" in r.text and st.invite(token) is not None  # the link already sent still works

    adm.post("/admin/settings/sharing", data={"csrf": adm.csrf, "invites": "1", "per_day": 1})
    assert st.setting("sharing") == {"invites": True, "per_day": 1}
    assert a.post(f"/datasets/{ds}/share", data={"csrf": a.csrf, "who": "late@uni.edu"}).status_code == 429
    bad = adm.post("/admin/settings/sharing", data={"csrf": adm.csrf, "invites": "1", "per_day": 0})
    assert bad.status_code == 400 and "between 1 and 10,000" in bad.text
