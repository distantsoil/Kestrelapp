"""#310 (D-UI-997): the resume import's paste box keeps a local draft across a reload.

The draft lives only in the page's own localStorage under one Kestrel key. It is restored into
an empty box after a reload, never over text already in the box, and removed when the box is
emptied (Clear) or an import is accepted (the server says so with an HX-Trigger event on the
accept response). A failed accept keeps it, so nothing typed is lost. The server never receives
it, so it is in no database row, backup, diagnostics bundle or log.

The script runs under node against a small fake page (no browser, no network); the accept
route runs through the app. All text is invented.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "kestrel" / "web" / "static" / "js" / "import-source.js"
KHEAD = ROOT / "kestrel" / "web" / "static" / "js" / "k-head.js"
KEY = "kestrel-import-draft"
EVENT = "kestrel-import-accepted"
DRAFT = "INVENTED DRAFT LINE: Ran the invented widget program for nine years."

_HARNESS = r"""
const vm = require('vm');
const fs = require('fs');
const SRC = fs.readFileSync(process.argv[2], 'utf8');
const HEAD = fs.readFileSync(process.argv[6], 'utf8');
const a = HEAD.indexOf('/* #310 draft epoch: start */');
const b = HEAD.indexOf('/* #310 draft epoch: end */');
const HEAD_BLOCK = (a >= 0 && b > a) ? HEAD.slice(a, b) : '';

function storage(blocked) {
  const m = new Map();
  const boom = () => { throw new Error('storage blocked'); };
  return {
    map: m,
    getItem: blocked ? boom : (k) => (m.has(k) ? m.get(k) : null),
    setItem: blocked ? boom : (k, v) => { m.set(k, String(v)); },
    removeItem: blocked ? boom : (k) => { m.delete(k); },
  };
}

// One page load: a fresh fake document and window over the same storage. The server renders the
// data epoch on <html> (data-k-epoch); k-head.js's block runs first, as it does in <head>.
function page(store, opts) {
  opts = opts || {};
  const epoch = opts.epoch === undefined ? 'e1' : opts.epoch;
  const dl = {}, wl = {};
  const html = { attrs: { 'data-k-epoch': epoch },
                 getAttribute(n) { return n in this.attrs ? this.attrs[n] : null; },
                 setAttribute(n, v) { this.attrs[n] = String(v); } };
  const ta = { value: opts.box || '', offsetParent: {}, focus() {},
               matches: (s) => s === '#import-form textarea[name=text]', closest: () => null };
  const picker = { value: '', files: [], focus() {}, dispatchEvent() {},
                   matches: (s) => s === '#import-form input[type=file]', closest: () => null };
  const out = { textContent: '', appendChild(n) { this.textContent += n.textContent || ''; } };
  const field = { value: '' };
  const form = {
    classList: { remove() {} }, querySelectorAll: () => [], matches: () => false,
    closest: () => null,
    querySelector: (s) => ({ 'input[type=file]': picker, 'textarea[name=text]': ta,
                             '[data-imp-source]': out,
                             '[data-imp-source-field]': field })[s] || null,
  };
  // The server stamps a real form with the epoch it was rendered from (#353).
  if (opts.stamp !== undefined) {
    form.stamp = opts.stamp;
    form.getAttribute = (n) => (n === 'data-k-draft-epoch' ? form.stamp : null);
  }
  const fold = opts.fold ? { clicked: 0, click() { this.clicked += 1; } } : null;
  const document = {
    documentElement: html,
    getElementById: (id) => (id === 'import-form' ? form : null),
    querySelector: (s) => (s === '[data-ob-fold="ob-paste"][aria-expanded="false"]' ? fold : null),
    createElement: () => ({ setAttribute() {}, textContent: '' }),
    createTextNode: (t) => ({ textContent: t }),
    addEventListener: (n, f) => { (dl[n] = dl[n] || []).push(f); },
  };
  const window = { localStorage: store,
                   addEventListener: (n, f) => { (wl[n] = wl[n] || []).push(f); } };
  class Event { constructor(type) { this.type = type; } }
  if (HEAD_BLOCK) vm.runInNewContext(HEAD_BLOCK, { window, document, localStorage: store });
  vm.runInNewContext(SRC, { window, document, Event });
  const fire = (n, target, extra) => (dl[n] || []).forEach(
    (f) => f(Object.assign({ type: n, target }, extra || {})));
  return {
    ta, field, fold, form, html, window,
    fire,
    type(v) { ta.value = v; fire('input', ta); },
    loaded() {
      fire('DOMContentLoaded', document);
      (wl.pageshow || []).forEach((f) => f({}));
      fire('htmx:load', form);
    },
    // Another tab of the same app wrote the key (the browser's storage event).
    told(key) { (wl.storage || []).forEach((f) => f({ key, newValue: store.getItem(key) })); },
  };
}

const r = {};
const D = process.argv[3];
const K = process.argv[4];
const E = process.argv[5];
const keys = (s) => Array.from(s.map.keys());
// The text a stored draft holds ('' for none).
const txt = (s) => {
  const v = s.map.get(K);
  if (v === undefined) return '';
  try { const o = JSON.parse(v); return (o && typeof o.text === 'string') ? o.text : ''; }
  catch (e) { return v; }
};
const stored = (epoch, text) => JSON.stringify({ epoch, text });
const ep = (s) => {
  try { return JSON.parse(s.map.get(K) || '{}').epoch || null; } catch (e) { return null; }
};

// Typing keeps the draft under the one key; a reload puts it back and the status line follows.
let s = storage();
let p = page(s); p.type(D);
r.saved_keys = keys(s); r.saved_value = txt(s);
r.saved_epoch = ep(s);
p = page(s); p.loaded();
r.restored = p.ta.value; r.restored_source = p.field.value;

// An old draft never overwrites text already in the box, on load or on a later event.
s = storage(); s.setItem(K, stored('e1', 'OLD DRAFT'));
p = page(s, { box: 'TYPED BEFORE THE SCRIPT RAN' }); p.loaded();
r.kept_typed = p.ta.value;
p = page(s); p.ta.value = 'TYPING NOW'; p.loaded(); p.fire('htmx:load', p.form);
r.kept_typing = p.ta.value;

// Clear: emptying the box (or leaving only spaces) removes the draft.
s = storage(); p = page(s); p.type(D); p.type('');
r.after_clear = keys(s);
p.type(D); p.type('   \n ');
r.after_blank = keys(s);
p = page(s); p.loaded(); r.after_clear_reload = p.ta.value;

// Import: the accept response's event removes it; a failed accept (no event) keeps it.
s = storage(); p = page(s); p.type(D); p.fire(E, p.form);
r.after_accept = keys(s);
p = page(s); p.loaded(); r.after_accept_reload = p.ta.value;
s = storage(); p = page(s); p.type(D);
p.fire('htmx:afterRequest', p.form, { detail: { successful: true } });
r.after_failed = txt(s);

// "Edit this text" puts the read text in the box: that is kept too.
s = storage(); p = page(s);
const pre = { textContent: 'READ FROM AN INVENTED FILE' };
const panel = { querySelector: (q) => (q === 'pre' ? pre : null) };
const btn = {
  closest: (q) => (q === '[data-testid="import-extracted"]' ? panel : btn),
  hasAttribute: (a) => a === 'data-imp-edit',
  getAttribute: (a) => (a === 'data-name' ? 'cv.docx' : null),
};
p.fire('click', btn);
r.after_edit = txt(s);

// The setup wizard keeps the box in a closed fold: a restored draft opens it, no draft does not.
s = storage(); s.setItem(K, stored('e1', D)); p = page(s, { fold: true }); p.loaded();
r.fold_opened = p.fold.clicked; r.fold_box = p.ta.value;
s = storage(); p = page(s, { fold: true }); p.loaded();
r.fold_untouched = p.fold.clicked;

// Storage turned off (a private window): nothing breaks and the box works.
s = storage(true); p = page(s); p.type(D); p.loaded(); p.fire(E, p.form);
r.blocked_box = p.ta.value;

// ---- D-UI-998 amendment 2: the draft belongs to the data it was typed against (its epoch).
// The reviewer's case: tab B holds the text; a reset (epoch e1 -> e2) lands on a page in tab A;
// B is told by the storage event, then types one character; a new page, and a restart.
s = storage();
let B = page(s, { epoch: 'e1' }); B.type(D);
const A = page(s, { epoch: 'e2' }); A.loaded();
r.reset_tab_a = txt(s);
B.told(K); B.type(D + 'x');
r.two_tab_text = txt(s);
p = page(s, { epoch: 'e2' }); p.loaded(); r.two_tab_new_page = p.ta.value;
p = page(s, { epoch: 'e2' }); p.loaded(); r.two_tab_restart = p.ta.value;

// The same without the storage event: B checks again before it saves.
s = storage();
B = page(s, { epoch: 'e1' }); B.type(D);
page(s, { epoch: 'e2' }).loaded();
B.type(D + 'y');
r.recheck_text = txt(s);

// B types after the reset but before any page of the new data loads (the reset ran in another
// browser or port): the next page of the new data discards it, and so does a restart.
s = storage();
B = page(s, { epoch: 'e1' }); B.type(D);
B.type(D + 'z');
p = page(s, { epoch: 'e2' }); p.loaded(); r.late_new_page = p.ta.value; r.late_text = txt(s);
p = page(s, { epoch: 'e2' }); p.loaded(); r.late_restart = p.ta.value;

// A restore (e2 -> e3) with a stale tab on the old data: the same.
s = storage();
B = page(s, { epoch: 'e2' }); B.type(D);
page(s, { epoch: 'e3' }).loaded();
B.told(K); B.type(D + 'r');
p = page(s, { epoch: 'e3' }); p.loaded(); r.restore_new_page = p.ta.value; r.restore_text = txt(s);

// A page of the current data keeps working after all of it: typing saves under its epoch.
p.type(D); r.fresh_saves = txt(s);
r.fresh_epoch = ep(s);
p = page(s, { epoch: 'e3' }); p.loaded(); r.fresh_restored = p.ta.value;

// k-head touches only this key, never another, and only when the epochs differ.
s = storage(); s.setItem('kestrel-theme', 'dark'); s.setItem(K, stored('e5', D));
page(s, { epoch: 'e5' });
r.same_epoch_kept = txt(s); r.theme_kept = s.map.get('kestrel-theme');
page(s, { epoch: 'e6' });
r.other_epoch_text = txt(s); r.theme_kept_2 = s.map.get('kestrel-theme');
r.tombstone_epoch = ep(s);
s = storage(); s.setItem(K, 'not json at all'); page(s, { epoch: 'e7' });
r.garbage_text = txt(s);

// The storage event alone: after the new data's page has emptied its own box (the key is gone,
// so there is nothing left to check against), the told tab still does not save.
s = storage();
B = page(s, { epoch: 'e1' }); B.type(D);
const A2 = page(s, { epoch: 'e2' }); A2.loaded();
B.told(K);
A2.type(D); A2.type('');
B.type(D + 'w');
r.told_only_text = txt(s);

// The page's epoch could not be read (""): nothing is restored and nothing is lost.
s = storage(); s.setItem(K, stored('e1', D));
p = page(s, { epoch: '' }); p.loaded();
r.no_epoch_box = p.ta.value; r.no_epoch_kept = txt(s);

// ---- D-UI-998 amendment 3: a restore answers in place, so the tab that ran it must move on.
const N1 = '1'.repeat(32), N2 = '2'.repeat(32);
// The restore's answer names the new epoch: the tab takes it and the old text goes at once.
s = storage();
p = page(s, { epoch: N1 }); p.type(D);
p.fire('kestrel-data-epoch', p.form, { detail: { value: N2 } });
r.answer_attr = p.html.getAttribute('data-k-epoch'); r.answer_text = txt(s); r.answer_epoch = ep(s);
// Then the same document moves in place to the Documents page: an empty box stays empty.
p.ta.value = ''; p.window.kDraftEpoch(N2); p.fire('htmx:load', p.form);
r.answer_then_nav_box = p.ta.value;
// Only the in-place navigation (no answer event, the review's probe): the fetched page's epoch
// reaches the tab before the new box is shown.
s = storage();
p = page(s, { epoch: N1 }); p.type(D);
p.ta.value = ''; p.window.kDraftEpoch(N2); p.fire('htmx:load', p.form);
r.nav_only_box = p.ta.value; r.nav_only_text = txt(s);
r.nav_only_attr = p.html.getAttribute('data-k-epoch');
// A tab told of newer data moves on once it shows that data: typing there is kept again.
s = storage();
B = page(s, { epoch: N1 }); B.type(D);
page(s, { epoch: N2 }).loaded();
B.told(K); B.type(D + 'q');
r.moved_stale_text = txt(s);
B.window.kDraftEpoch(N2); B.type(D + 'm');
r.moved_on_text = txt(s); r.moved_on_epoch = ep(s);
// An answer whose value is not an epoch changes nothing.
s = storage();
p = page(s, { epoch: N1 }); p.type(D);
p.fire('kestrel-data-epoch', p.form, { detail: { value: 'not an epoch' } });
p.fire('kestrel-data-epoch', p.form, { detail: {} });
r.bad_answer_attr = p.html.getAttribute('data-k-epoch'); r.bad_answer_text = txt(s);
// No epoch (""): nothing is saved, and a draft saved under "" is never put back.
s = storage();
p = page(s, { epoch: '' }); p.type(D);
r.empty_epoch_keys = keys(s);
s = storage(); s.setItem(K, stored('', D));
p = page(s, { epoch: '' }); p.loaded();
r.empty_epoch_box = p.ta.value;

// ---- #353 (D-UI-998 amendment 7): the box saves and restores only under the epoch it was
// rendered from, however far the tab's own <html> attribute has moved since.
s = storage();
p = page(s, { epoch: N1, stamp: N1 }); p.type(D);
p.fire('kestrel-data-epoch', p.form, { detail: { value: N2 } });
p.type(D + 'x');
r.old_box_text = txt(s); r.old_box_epoch = ep(s);
p.form.stamp = N2; p.type(D);  // the next page of the new data brings a new box
r.new_box_text = txt(s); r.new_box_epoch = ep(s);
// An old box never takes a draft of the new data either.
s = storage(); s.setItem(K, stored(N2, D));
p = page(s, { epoch: N2, stamp: N1 }); p.loaded();
r.old_box_restored = p.ta.value;
// A box rendered when the epoch could not be read keeps nothing.
s = storage(); p = page(s, { epoch: N1, stamp: '' }); p.type(D);
r.unstamped_keys = keys(s);

console.log(JSON.stringify(r));
"""


@pytest.fixture(scope="module")
def run(tmp_path_factory) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    harness = tmp_path_factory.mktemp("draft") / "harness.js"
    harness.write_text(_HARNESS, encoding="utf-8")
    done = subprocess.run([node, str(harness), str(JS), DRAFT, KEY, EVENT, str(KHEAD)],
                          capture_output=True, text=True, encoding="utf-8", timeout=60,
                          check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_typing_keeps_the_draft_under_one_kestrel_key(run):
    assert run["saved_keys"] == [KEY]
    assert run["saved_value"] == DRAFT
    assert run["saved_epoch"] == "e1"  # saved with the page's data epoch


def test_a_reload_restores_the_draft_into_the_box(run):
    assert run["restored"] == DRAFT
    assert run["restored_source"] == "paste"  # the status line reads the restored text


def test_an_old_draft_never_overwrites_text_in_the_box(run):
    assert run["kept_typed"] == "TYPED BEFORE THE SCRIPT RAN"
    assert run["kept_typing"] == "TYPING NOW"


def test_clearing_the_box_removes_the_draft(run):
    assert run["after_clear"] == []
    assert run["after_blank"] == []
    assert run["after_clear_reload"] == ""


def test_an_accepted_import_removes_the_draft(run):
    assert run["after_accept"] == []
    assert run["after_accept_reload"] == ""


def test_a_failed_import_keeps_the_draft(run):
    assert run["after_failed"] == DRAFT


def test_edited_read_text_is_kept_as_the_draft(run):
    assert run["after_edit"] == "READ FROM AN INVENTED FILE"


def test_the_wizard_opens_its_paste_fold_only_for_a_restored_draft(run):
    assert run["fold_opened"] == 1 and run["fold_box"] == DRAFT
    assert run["fold_untouched"] == 0


def test_blocked_storage_breaks_nothing(run):
    assert run["blocked_box"] == DRAFT


# ------------------------- D-UI-998 amendment 2: a draft belongs to the data it was typed against
def test_a_second_tab_open_during_a_reset_cannot_bring_the_draft_back(run):
    """The review's blocker: tab B holds the text through a reset and types one character."""
    assert run["reset_tab_a"] == ""  # the first page of the new data discards it
    assert run["two_tab_text"] == ""  # B, told by the storage event, no longer saves
    assert run["two_tab_new_page"] == ""
    assert run["two_tab_restart"] == ""


def test_a_stale_tab_checks_again_before_it_saves(run):
    assert run["recheck_text"] == ""


def test_a_draft_saved_against_old_data_is_discarded_by_the_next_page_and_a_restart(run):
    assert run["late_new_page"] == "" and run["late_text"] == ""
    assert run["late_restart"] == ""


def test_a_restore_with_a_stale_tab_open_cannot_bring_the_draft_back(run):
    assert run["restore_new_page"] == "" and run["restore_text"] == ""


def test_a_page_of_the_current_data_still_keeps_its_draft(run):
    assert run["fresh_saves"] == DRAFT and run["fresh_epoch"] == "e3"
    assert run["fresh_restored"] == DRAFT


def test_k_head_discards_only_a_draft_of_other_data_and_touches_no_other_key(run):
    assert run["same_epoch_kept"] == DRAFT
    assert run["other_epoch_text"] == ""
    assert run["tombstone_epoch"] == "e6"  # what is left holds the epoch and no text
    assert run["theme_kept"] == "dark" and run["theme_kept_2"] == "dark"
    assert run["garbage_text"] == ""


def test_a_tab_told_of_newer_data_stops_saving_even_when_the_key_is_gone(run):
    assert run["told_only_text"] == ""


def test_a_page_without_an_epoch_restores_nothing_and_loses_nothing(run):
    assert run["no_epoch_box"] == ""
    assert run["no_epoch_kept"] == DRAFT


# ------------------------- D-UI-998 amendment 3: the tab that ran a restore never brings it back
def test_a_restore_answer_moves_its_tab_to_the_new_data_at_once(run):
    assert run["answer_attr"] == "2" * 32
    assert run["answer_text"] == "" and run["answer_epoch"] == "2" * 32
    assert run["answer_then_nav_box"] == ""


def test_an_in_place_navigation_to_new_data_never_restores_the_old_draft(run):
    """The round 2 review's probe: no answer event, only the in-place page change."""
    assert run["nav_only_attr"] == "2" * 32
    assert run["nav_only_box"] == "" and run["nav_only_text"] == ""


def test_a_tab_that_moves_on_to_the_new_data_keeps_drafts_again(run):
    assert run["moved_stale_text"] == ""
    assert run["moved_on_text"] == DRAFT + "m" and run["moved_on_epoch"] == "2" * 32


def test_an_answer_that_names_no_epoch_changes_nothing(run):
    assert run["bad_answer_attr"] == "1" * 32
    assert run["bad_answer_text"] == DRAFT


def test_without_an_epoch_nothing_is_kept_or_put_back(run):
    assert run["empty_epoch_keys"] == []
    assert run["empty_epoch_box"] == ""


def test_in_place_navigation_hands_the_fetched_epoch_to_the_one_owning_function():
    ui = (ROOT / "kestrel" / "web" / "static" / "js" / "kestrel-ui.js").read_text(encoding="utf-8")
    shell = ui[ui.index("function navShell(d)"):ui.index("function navMove(")]
    assert "nh.getAttribute('data-k-epoch')" in shell
    assert "root.kDraftEpoch(ep)" in shell
    head = KHEAD.read_text(encoding="utf-8")
    assert "window.kDraftEpoch = kDraftEpoch;" in head
    assert "'kestrel-data-epoch'" in head


# ------------------------- D-UI-998 amendment 7: the box's own epoch, stamped by the server
def test_a_box_of_replaced_data_saves_nothing_after_the_tab_moves_on(run):
    assert run["old_box_text"] == "" and run["old_box_epoch"] == "2" * 32
    assert run["new_box_text"] == DRAFT and run["new_box_epoch"] == "2" * 32


def test_a_box_of_replaced_data_is_given_no_draft(run):
    assert run["old_box_restored"] == ""


def test_a_box_rendered_without_an_epoch_keeps_nothing(run):
    assert run["unstamped_keys"] == []


@pytest.mark.usefixtures("_isolate_data_home")
def test_every_import_form_is_stamped_with_its_pages_epoch():
    """The script falls back to the tab's epoch for a form with no stamp, so none may lack it."""
    from test_onboarding import _app as onboarding_app
    from test_onboarding import _jump

    templates = (ROOT / "kestrel" / "web" / "templates").rglob("*.html")
    forms = [m for t in templates
             for m in re.findall(r'<form id="import-form"[^>]*>', t.read_text(encoding="utf-8"))]
    assert len(forms) == 2
    assert all('data-k-draft-epoch="{{ draft_epoch() }}"' in f for f in forms)
    with onboarding_app() as c:
        _jump("resume", visited=["welcome", "models", "about"])
        for path in ("/documents", "/onboarding"):
            html = c.get(path).text
            assert f'id="import-form" data-k-draft-epoch="{_epoch(html)}"' in html, path


# ------------------------------------------------------------------ the script sends nothing
def test_the_draft_key_lives_only_in_the_import_script():
    """One key, two owners in the page: the import script, and k-head.js, which only discards a
    draft of replaced data (D-UI-998 amendment 2). No server code or template names it."""
    owners = []
    for path in (ROOT / "kestrel").rglob("*"):
        if path.is_file() and path.suffix in {".py", ".html", ".js", ".yml", ".yaml", ".json"}:
            if KEY in path.read_text(encoding="utf-8", errors="ignore"):
                owners.append(path.relative_to(ROOT).as_posix())
    assert sorted(owners) == ["kestrel/web/static/js/import-source.js",
                              "kestrel/web/static/js/k-head.js"]


def test_the_import_script_has_no_way_to_send_anything():
    """The draft never leaves the page: the script makes no request of its own, and confidential
    mode changes nothing about it (it is the person's own text, kept on this computer)."""
    src = JS.read_text(encoding="utf-8")
    for word in ("fetch(", "XMLHttpRequest", "sendBeacon", "htmx.ajax", "WebSocket",
                 "EventSource", "sessionStorage", "document.cookie", "console.", "confidential"):
        assert word not in src, word


# ------------------------------------------------------------ the accept route's success event
def _accept(data: dict, headers: dict | None = None):
    from test_confidential_settable import _app

    client, _ids = _app(confidential=False, with_docs=False)
    with client:
        return client.post("/api/documents/import/accept", data=data, headers=headers or {})


def _base(**extra) -> dict:
    from test_confidential_settable import _RESUME, _proposal

    prop = _proposal()
    return {"proposal_json": prop.value.model_dump_json(), "text": _RESUME,
            "track": "employment", "doc_kind": "resume", **extra}


@pytest.mark.usefixtures("_isolate_data_home")
def test_an_accepted_import_tells_the_page_to_drop_the_draft():
    r = _accept(_base(), {"HX-Request": "true"})
    assert "Created." in r.text
    assert r.headers.get("HX-Trigger") == EVENT


@pytest.mark.usefixtures("_isolate_data_home")
def test_the_wizard_accept_tells_the_page_before_it_moves_on():
    r = _accept(_base(ob="1", approved="1"), {"HX-Request": "true"})
    assert r.headers.get("HX-Redirect", "").startswith("/onboarding?step=")
    assert r.headers.get("HX-Trigger") == EVENT


@pytest.mark.usefixtures("_isolate_data_home")
def test_a_refused_or_failed_accept_keeps_the_draft():
    r = _accept(_base(ob="1"), {"HX-Request": "true"})  # not approved: nothing written
    assert r.headers.get("HX-Retarget") == "#ob-approve-error"
    assert "HX-Trigger" not in r.headers
    r = _accept(_base(proposal_json="{not json"), {"HX-Request": "true"})
    assert "Could not accept the import" in r.text
    assert "HX-Trigger" not in r.headers


@pytest.mark.usefixtures("_isolate_data_home")
def test_a_rejected_import_keeps_the_draft_and_a_saved_one_drops_it(monkeypatch):
    """The write boundary refuses the proposal: nothing saved, the draft stays. The resume is
    saved but its proof points are not: the import was accepted, so the draft goes."""
    from test_error_code_surfaces import _refuse_accept

    from kestrel.docs.imports import ImportRejected, ProofPointsNotSaved

    r = _refuse_accept(monkeypatch, ImportRejected("an invented refused line"))
    assert 'class="warnbox"' in r.text and "HX-Trigger" not in r.headers
    r = _refuse_accept(monkeypatch, ProofPointsNotSaved(7, "permission was denied"))
    assert "Your resume was saved" in r.text
    assert r.headers.get("HX-Trigger") == EVENT


# ------------------------------------------------------- never in a backup or diagnostics file
@pytest.mark.usefixtures("_isolate_data_home")
def test_the_draft_is_in_no_backup_or_diagnostics_bundle(tmp_path):
    """The server never receives the draft: after the import page is served and an import is
    accepted, neither the backup nor the diagnostics bundle names the key or holds draft text
    that was typed but never submitted."""
    from test_confidential_settable import _app

    from kestrel.config import get_settings
    from kestrel.services import diagnostics
    from kestrel.services.backup import create_backup

    client, _ids = _app(confidential=False, with_docs=False)
    with client:
        assert client.get("/documents").status_code == 200
        client.post("/api/documents/import/accept", data=_base(), headers={"HX-Request": "true"})
    for archive in (create_backup(tmp_path / "backup"),
                    diagnostics.build_bundle(get_settings(), out_dir=tmp_path / "diag")):
        with zipfile.ZipFile(archive) as z:
            for name in z.namelist():
                body = z.read(name)
                assert KEY.encode() not in body, name
                assert DRAFT.encode() not in body, name


# ------------------------------- the data epoch: changes on every reset and restore (D-UI-998)
_EPOCH = re.compile(r'<html[^>]* data-k-epoch="([^"]*)"')


def _epoch(html: str) -> str:
    m = _EPOCH.search(html)
    assert m, "the page carries no data epoch"
    return m.group(1)


@pytest.mark.usefixtures("_isolate_data_home")
def test_every_page_carries_one_steady_epoch_that_holds_no_data():
    from test_onboarding import _app as onboarding_app

    with onboarding_app() as c:
        first = _epoch(c.get("/documents").text)
        assert re.fullmatch(r"[0-9a-f]{32}", first)  # a random token, nothing of the person's
        assert _epoch(c.get("/onboarding").text) == first
        assert _epoch(c.get("/settings").text) == first


def _epoch_rows() -> list:
    import sqlite3

    from kestrel import paths

    conn = sqlite3.connect(str(paths.db_path()))
    try:
        return conn.execute("SELECT key, value FROM setting WHERE key = 'import_draft_epoch'"
                            ).fetchall()
    finally:
        conn.close()


@pytest.mark.usefixtures("_isolate_data_home")
def test_a_page_view_reads_the_epoch_and_writes_nothing():
    """Amendment 5: a page view writes nothing, so data no reset or restore has replaced yet has
    the fixed starting epoch and no row is made for it."""
    from test_onboarding import _app as onboarding_app

    from kestrel.web.import_draft import START_EPOCH

    with onboarding_app() as c:
        for path in ("/documents", "/settings", "/onboarding"):
            assert _epoch(c.get(path).text) == START_EPOCH
        assert _epoch_rows() == []


@pytest.mark.usefixtures("_isolate_data_home")
def test_a_reset_stopped_midway_changes_the_epoch_and_a_busy_one_does_not(monkeypatch):
    from test_onboarding import _app as onboarding_app

    from kestrel.services import reset as reset_mod

    c = onboarding_app()
    before = _epoch(c.get("/documents").text)

    async def busy(*_a, **_k):
        raise reset_mod.ResetBusy("invented: a run is going")

    monkeypatch.setattr(reset_mod, "reset_in_app", busy)
    r = c.post("/onboarding/restart", data={"choice": "clear", "confirm": "RESET",
                                            "keep_keys": "on"}, follow_redirects=False)
    assert "reset_busy" in r.headers["location"]
    assert _epoch(c.get("/documents").text) == before  # nothing was cleared

    async def stopped(*_a, **_k):
        raise OSError("invented: stopped midway")

    monkeypatch.setattr(reset_mod, "reset_in_app", stopped)
    r = c.post("/onboarding/restart", data={"choice": "clear", "confirm": "RESET",
                                            "keep_keys": "on"}, follow_redirects=False)
    assert "reset_stopped" in r.headers["location"]
    after = _epoch(c.get("/documents").text)
    assert after != before and re.fullmatch(r"[0-9a-f]{32}", after)


@pytest.mark.usefixtures("_isolate_data_home")
def test_a_reset_changes_the_epoch_and_a_refused_one_does_not(monkeypatch):
    from test_onboarding import _app as onboarding_app

    c = onboarding_app()
    before = _epoch(c.get("/documents").text)
    c.post("/onboarding/restart", data={"choice": "clear", "confirm": "reset",
                                        "keep_keys": "on"}, follow_redirects=False)
    assert _epoch(c.get("/documents").text) == before  # refused: the data is untouched
    c.post("/onboarding/restart", data={"choice": "keep"}, follow_redirects=False)
    assert _epoch(c.get("/documents").text) == before  # "keep my details" is not a reset
    r = c.post("/onboarding/restart", data={"choice": "clear", "confirm": "RESET",
                                            "keep_keys": "on"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/onboarding"
    after = _epoch(c.get("/onboarding").text)
    assert after != before and re.fullmatch(r"[0-9a-f]{32}", after)


@pytest.mark.usefixtures("_isolate_data_home")
def test_a_reset_with_files_in_use_still_changes_the_epoch(monkeypatch):
    """The data was cleared even though some files could not be removed."""
    from types import SimpleNamespace

    from test_onboarding import _app as onboarding_app

    from kestrel.services import reset as reset_mod

    async def cleared(*_a, **_k):
        return SimpleNamespace(failed=["an-invented-file.pdf"])

    monkeypatch.setattr(reset_mod, "reset_in_app", cleared)
    c = onboarding_app()
    before = _epoch(c.get("/documents").text)
    r = c.post("/onboarding/restart", data={"choice": "clear", "confirm": "RESET",
                                            "keep_keys": "on"}, follow_redirects=False)
    assert "msg=reset_files_in_use" in r.headers["location"]
    assert _epoch(c.get("/documents").text) != before


@pytest.mark.usefixtures("_isolate_data_home")
def test_a_restore_changes_the_epoch_even_to_a_backup_of_the_same_data(tmp_path):
    from starlette.testclient import TestClient

    from kestrel.db import migrate
    from kestrel.services.backup import create_backup
    from kestrel.web.app import build_app

    migrate.run_migrations()
    with TestClient(build_app(worker=False)) as c:
        before = _epoch(c.get("/documents").text)
        archive = create_backup(tmp_path).read_bytes()  # carries the epoch it was taken under
        bad = c.post("/settings/restore", data={"from_settings": "1"},
                     files={"backup_file": ("x.zip", b"not a zip", "application/zip")})
        assert "warnbox" in bad.text
        assert _epoch(c.get("/documents").text) == before
        seen = {before}
        for extra in ({"from_settings": "1"}, {}):
            ok = c.post("/settings/restore", data=extra,
                        files={"backup_file": ("kestrel-backup.zip", archive, "application/zip")})
            assert ok.status_code == 200 and "warnbox" not in ok.text, ok.text
            now = _epoch(c.get("/documents").text)
            assert now not in seen
            seen.add(now)


@pytest.mark.usefixtures("_isolate_data_home")
def test_the_settings_restore_answer_names_the_new_epoch(tmp_path):
    """Settings answers a restore in place (htmx): the answer carries the epoch every later page
    renders, so the tab that ran it moves on before anything else is shown (amendment 3)."""
    from starlette.testclient import TestClient

    from kestrel.db import migrate
    from kestrel.services.backup import create_backup
    from kestrel.web.app import build_app

    migrate.run_migrations()
    with TestClient(build_app(worker=False)) as c:
        before = _epoch(c.get("/documents").text)
        archive = create_backup(tmp_path).read_bytes()
        bad = c.post("/settings/restore", data={"from_settings": "1"},
                     files={"backup_file": ("x.zip", b"not a zip", "application/zip")})
        assert "kestrel-data-epoch" not in (bad.headers.get("HX-Trigger") or "")
        ok = c.post("/settings/restore", data={"from_settings": "1"},
                    files={"backup_file": ("kestrel-backup.zip", archive, "application/zip")})
        assert ok.status_code == 200 and "warnbox" not in ok.text, ok.text
        named = json.loads(ok.headers["HX-Trigger"])["kestrel-data-epoch"]
        assert re.fullmatch(r"[0-9a-f]{32}", named)
        assert named != before
        assert _epoch(c.get("/documents").text) == named
