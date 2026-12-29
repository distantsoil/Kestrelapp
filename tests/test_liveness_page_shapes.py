"""How a job page reads as closed, open or unclear (D-INTEL-39874), on the shapes the common job
sites use: their usual classes and wrappers, every word invented. Each shape has a closed page and
an open one; an open page often carries the closed words where a visitor does not see them."""

from __future__ import annotations

import pytest

from kestrel.intelligence.liveness import page_verdict

GONE = "This job is no longer available"
FULL = "We are no longer accepting applications for this role"
JOB = "<h1 class='title'>Pastry Chef</h1><p>Bake bread for a small harbor kitchen.</p>"


def _page(body: str, head: str = "") -> str:
    top = f"<html lang='en'><head><title>Pastry Chef</title>{head}</head>"
    return f"<!DOCTYPE html>{top}{body}</html>"


# shape: (closed page, its verdict, open page, its verdict)
SHAPES = {
    "greenhouse": (
        _page(f"<body class='job-board'><main class='main font-secondary' id='content'><div class="
              f"'job__error alert' role='alert'><p class='body "
              f"body--medium'>{GONE}.</p></div></main>"),
        "closed",
        _page(f"<body class='job-board'><main class='main'><div class='job__header'>{JOB}<button "
              "class='btn btn--pill' aria-label='Apply'>Apply</button></div></main>"
              f"<script>window.__ctx = {{closed: '{GONE}'}}</script>"),
        "live"),
    "lever": (
        _page("<body class='404'><div class='page-centered'><div class='error-page'><h2 class="
              f"'posting-headline'>{GONE}.</h2><a class='main-footer-logo' href='/'>All jobs</a>"
              "</div></div>"),
        "closed",
        _page(f"<body class='show'><div class='section page-centered posting-header'>{JOB}<div "
        f"class="
              "'postings-btn-wrapper'><a class='postings-btn template-btn-submit' href='/a'>"
              "Apply for this job</a></div></div>"),
        "live"),
    "workday": (
        _page("<body><div id='root'><div data-automation-id='errorContainer' class='css-1x2y3z'>"
              f"<span data-automation-id='errorMessage' class='css-9ab'>{GONE}</span></div></div>"),
        "closed",
        _page(f"<body><div id='root'><div class='css-1x2y3z' data-automation-id='jobPage'>{JOB}"
              "<a role='button' data-automation-id='adventureButton' "
              "href='/a'>Apply</a></div></div>"
              f"<script type='application/json'>{{\"expired\": \"{GONE}\"}}</script>"),
        "live"),
    "smartrecruiters": (
        _page("<body class='jobad-page'><main class='jobad site' itemscope><div "
        "class='job-sections "
              f"wrapper'><p class='notification notification--info'>{FULL}.</p>{JOB}</div></main>"),
        "closed",
        _page(f"<body><main class='jobad site'><div class='wrapper'>{JOB}<a id='st-apply' class="
              "'button button--primary' href='/a'><span>I'm interested</span></a></div>"
              f"<div class='c-overlay' id='expired'><p>{GONE}</p></div></main>"),
        "unclear"),
    "ashby": (
        _page("<body><div id='root'><div class='_container_ud4nd_29'><div class='_banner_x1 "
              f"overflow-hidden'><p class='_text_ab3'>{GONE}.</p></div></div></div>"),
        "closed",
        _page(f"<body><div id='root'><div class='_container_ud4nd_29'>{JOB}<a class='_button_8w' "
              "href='/a'><span class='_label'>Apply for this Job</span></a></div></div>"),
        "live"),
    "workable": (
        _page("<body><div id='app'><main role='main' class='styles--1xY'><section "
        "data-ui='job-closed'"
              f" class='styles--3aB'><h2 class='styles--9q'>{GONE}</h2></section></main></div>"),
        "closed",
        _page(f"<body><div id='app'><main role='main' class='styles--1xY'>{JOB}<a "
        f"data-ui='apply-button'"
              " class='button--2de5X' href='/a'>Apply for this job</a></main></div>"
              f"<div role='dialog' aria-modal='true'><p>{GONE}</p></div>"),
        "unclear"),
    "icims": (
        _page("<body class='iCIMS_Body'><div class='iCIMS_MainWrapper'><table "
        "class='iCIMS_Table'><tr>"
              f"<td class='iCIMS_ErrorMsg'>{GONE} or has been filled.</td></tr></table></div>"),
        "closed",
        _page(f"<body><div class='iCIMS_MainWrapper'>{JOB}<div class='iCIMS_JobOptions'><a class="
              "'iCIMS_ApplyOnlineButton' href='/a'>Apply for this job online</a></div></div>"
              f"<div id='expiredPopup' class='iCIMS_Popup'>{GONE}</div>"),
        "unclear"),
    "taleo": (
        _page("<body class='bodytemplate'><table id='mainTable' cellpadding='0'><tr><td><div class="
              f"'errorMessagePanel' tabindex='-1'><span class='error'>{FULL}.</span></div>"),
        "closed",
        _page(f"<body><table id='mainTable'><tr><td>{JOB}<input type='submit' value='Apply Online' "
              f"class='btn'></td></tr></table><div style='display:none' id='msg'>{GONE}</div>"),
        "unclear"),
    "bamboohr": (
        _page("<body class='BambooHR'><div id='js-careers-root'><div class='fabric-1k2 "
        "fabric-root'>"
              f"<div class='fabric-9z'><p class='fabric-7t'>{GONE}.</p></div></div></div>"),
        "closed",
        _page(f"<body><div id='js-careers-root'><div class='fabric-1k2'>{JOB}<button type='button' "
              "class='fabric-5v'>Apply for This Job</button></div></div>"
              f"<template id='closed'><p>{GONE}</p></template>"),
        "live"),
    "job board": (
        _page("<body data-tn='viewjob'><div id='viewJobSSRRoot'><div class='jobsearch-JobComponent "
              f"css-u4y1in'><div role='status' "
              f"class='css-e1'><h3>{FULL}</h3></div>{JOB}</div></div>"),
        "closed",
        _page(f"<body><div id='viewJobSSRRoot'><div class='css-u4y1in'>{JOB}<div class='css-aa'>"
              "<button class='css-jx' aria-haspopup='true'><span><span>Apply "
              "now</span></span></button>"
              f"</div></div></div><div class='toast-root' aria-hidden='true'>{GONE}</div>"),
        "unclear"),
    "network": (
        _page("<body dir='ltr'><main class='main' id='main-content' role='main'><section class="
              f"'top-card-layout'>{JOB}<figure class='closed-job'><figcaption "
              f"class='closed-job__flavor'>"
              "No longer accepting applications</figcaption></figure></section></main>"),
        "closed",
        _page(f"<body dir='ltr'><main class='main'><section "
        f"class='top-card-layout'>{JOB}<button class="
              "'top-card-layout__cta' data-modal='apply-modal'>Apply</button></section><ul class="
              f"'similar-jobs'><li><h3>Baker</h3><p class='meta'>{FULL}</p></li></ul></main>"),
        "unclear"),
    "jobvite": (
        _page("<body class='jv-desktop'><div class='jv-wrapper'><article class='jv-page-body'><div "
              f"class='jv-page-message' "
              f"data-ng-controller='m'><h2>{GONE}</h2></div></article></div>"),
        "closed",
        _page(f"<body><div class='jv-wrapper'><article class='jv-page-body'>{JOB}<a href='/a' "
        f"class="
              f"'jv-button jv-button-primary'>Apply</a><p "
              f"class='ng-hide'>{GONE}</p></article></div>"),
        "unclear"),
    "teamtailor": (
        _page("<body class='font-company-body'><main><section class='block-px-container'><div "
        "class="
              f"'mx-auto max-w-750 relative overflow-hidden'><p class='text-lg'>{FULL}.</p></div>"
              "</section></main>"),
        "closed",
        _page(f"<body><main><section class='block-px-container'>{JOB}<a class='careersite-button' "
              "href='/a'><span class='truncate'>Apply for this job</span></a></section>"
              f"<div class='hidden md:block'>{GONE}</div></main>"),
        "unclear"),
    "wordpress": (
        _page("<body class='single single-job_listing'><div id='page' class='site'><article class="
              "'job_listing status-expired'><div class='single_job_listing'><div "
              "class='job-manager-info'>"
              f"{GONE}.</div></div></article></div>"),
        "closed",
        _page(f"<body><div id='page' class='site'><article class='job_listing'>{JOB}<div class="
              "'job_application application'><input type='button' class='application_button' "
              f"value='Apply for job'></div></article></div><!-- {GONE} -->"),
        "live"),
    "script only": (  # the page is empty until its script runs, so nothing plain says it is closed
        _page(f"<body><div id='__next'></div><script "
        f"id='__NEXT_DATA__'>{{\"m\": \"{GONE}\"}}</script>"
              "<noscript>Please turn on scripts.</noscript>"),
        "live",
        _page(f"<body><div id='__next'></div><script "
        f"id='__NEXT_DATA__'>{{\"m\": \"{GONE}\"}}</script>"),
        "live"),
}


@pytest.mark.parametrize("shape", list(SHAPES))
def test_a_closed_page_of_a_job_site(shape):
    page, verdict, _, _ = SHAPES[shape]
    assert page_verdict(page) == verdict


@pytest.mark.parametrize("shape", list(SHAPES))
def test_an_open_page_of_a_job_site_is_never_closed(shape):
    _, _, page, verdict = SHAPES[shape]
    assert page_verdict(page) == verdict


@pytest.mark.parametrize("offer", [
    "<a href='/a'>Apply now</a>", "<button>Apply</button>", "<a href='/a'><b>Easy</b> Apply</a>",
    "<input type='submit' value='Apply for this job'>",
], ids=["link", "button", "nested", "input"])
def test_a_page_that_still_offers_to_apply_is_unclear(offer):
    notice = f"<div class='msg'>{GONE}</div>"
    assert page_verdict(_page(f"<body>{JOB}{notice}{offer}")) == "unclear"
    assert page_verdict(_page(f"<body>{JOB}{offer}{notice}")) == "unclear"


@pytest.mark.parametrize("other", [
    "<a href='/faq'>How to apply</a>", "<button disabled>Apply</button>", "<p>Apply now</p>",
    "<div hidden><a href='/a'>Apply now</a></div>", "<button>Apply filters</button>",
], ids=["help", "disabled", "words", "hidden", "filters"])
def test_what_is_not_an_offer_to_apply_does_not_hold_back_the_notice(other):
    assert page_verdict(_page(f"<body>{JOB}<p class='msg'>{GONE}</p>{other}")) == "closed"


@pytest.mark.parametrize("attrs", [
    "class='a b' id='c'", "data-x='hidden'", "lang='en' dir='ltr'", "itemprop='description'",
    "role='alert'", "role='status'", "role='region'", "aria-hidden='false'", "style='color:red'",
    "class='overflow-hidden'", "class='overflow-y-hidden'", "class='hideous'",
])
def test_an_ordinary_attribute_leaves_the_notice_plain(attrs):
    assert page_verdict(_page(f"<body><div {attrs}><p>{GONE}</p></div>")) == "closed"


@pytest.mark.parametrize("attrs", [
    "hidden", "inert", "popover", "x-cloak", "aria-hidden='true'", "aria-hidden",
    "aria-modal='true'",
    "role='dialog'", "role='alertdialog'", "role='tabpanel'",
    "style='opacity:0'", "style='max-height:0'", "style='clip:rect(0,0,0,0)'",
    "style='position:absolute;left:-9999px'", "style='VISIBILITY:hidden'",
    "class='is-hidden'", "class='md:hidden'", "class='d-none'", "class='hide'", "class='js_hide'",
    "class='invisible'", "class='w-condition-invisible'", "class='sr-only'",
    "class='visually-hidden'", "class='jobModal'", "id='closed-dialog'", "class='popup'",
    "class='c-overlay'", "class='drawer__body'", "class='collapse'", "class='tab-pane active'",
    "class='tabPanel'", "class='pop-up'", "class='tabpanel'",
    "class='accordion-item'", "class='dropdown-menu'", "class='tooltip'",
    "class='toast'", "class='ng-hide'",
])
def test_a_sign_of_hiding_on_the_notice_or_around_it_is_unclear(attrs):
    assert page_verdict(_page(f"<body><div {attrs}>{GONE}</div>")) == "unclear"
    assert page_verdict(_page(f"<body><div {attrs}><p "
    f"class='m'><b>{GONE}</b></p></div>")) == "unclear"
    assert page_verdict(_page(f"<body><div {attrs}>x</div><p class='m'>{GONE}</p>")) == "closed"


@pytest.mark.parametrize("piece", [
    "<script>'{}'</script>", "<style>/* {} */</style>", "<!-- {} -->", "<noscript>{}</noscript>",
    "<template><p>{}</p></template>", "<div data-m='{}'></div>",
], ids=["script", "style", "comment", "noscript", "template", "attribute"])
def test_words_a_visitor_never_sees_are_no_notice(piece):
    assert page_verdict(_page("<body>" + JOB + piece.replace("{}", GONE))) == "live"


def test_an_unknown_class_hidden_by_a_stylesheet_is_the_stated_limit():
    """The stylesheet is not read: such a page closes only when it offers no way to apply."""
    page = f"<style>.msg{{display:none}}</style><div class='msg'>{GONE}</div>"
    assert page_verdict(_page("<body>" + page + "<a href='/a'>Apply now</a>")) == "unclear"
    assert page_verdict(_page("<body>" + page)) == "closed"


@pytest.mark.parametrize("label", [
    "Apply with LinkedIn", "Apply via Indeed", "Apply on company site",
    "Apply on the company's site", "Submit application", "Submit your application",
    "Start application",
    "Apply now (opens in new tab)", "Apply now <span>(opens in a new window)</span>",
    "Apply, opens in new tab", "Apply for the job", "Click here to apply", "\u2192 Apply",
])
def test_a_plain_label_that_offers_to_apply_holds_back_the_notice(label):
    notice = f"<style>.msg{{display:none}}</style><div class='msg'>{GONE}</div>"
    assert page_verdict(_page(f"<body>{JOB}{notice}<a href='/a'>{label}</a>")) == "unclear"


@pytest.mark.parametrize("label", [
    "Apply filters", "Submit feedback", "How to apply", "Applications",
])
def test_a_label_about_something_else_does_not_hold_back_the_notice(label):
    page = _page(f"<body>{JOB}<p>{GONE}</p><a href='/a'>{label}</a>")
    assert page_verdict(page) == "closed"


@pytest.mark.parametrize("style", [
    "display:flex", "display:block", "position:sticky;bottom:0", "position:relative",
    "position:fixed;left:50%;transform:translate(-50%, -50%)", "min-height:100vh", "min-height:0",
    "height:100%", "height:calc(100vh - 60px)", "line-height:1.5", "opacity:1", "opacity:0.9",
    "visibility:visible", "max-width:1200px;margin:-8px",
])
def test_a_style_whose_value_hides_nothing_leaves_its_text_in_sight(style):
    notice = f"<div class='msg'>{GONE}</div>"
    assert page_verdict(_page(f"<body><div style='{style}'>{notice}</div>")) == "closed"
    offer = f"<div style='{style}'><a href='/a'>Apply now</a></div>"
    assert page_verdict(_page(f"<body>{notice}{offer}")) == "unclear"


@pytest.mark.parametrize("style", [
    "display:none", "color:red; DISPLAY : None !important", "display:var(--shown)",
    "visibility:hidden", "visibility:collapse", "content-visibility:hidden", "opacity:0",
    "opacity: 0.0", "opacity:.01", "opacity:0%", "height:0", "height:1px;overflow:hidden",
    "max-height:0px", "position:absolute;width:1px", "clip:rect(1px,1px,1px,1px)",
    "clip-path:inset(50%)", "position:absolute;left:-9999px", "position:fixed;top:-100vh",
    "position:absolute;left:9999px", "position:absolute;inset:0 auto auto -999em",
    "position:absolute;margin-left:-9999px", "position:absolute;transform:translateX(-100%)",
    "position:absolute;transform:scale(0)", "position:absolute;z-index:-1",
    "display:/**/none", "d\\69splay:none",
])
def test_a_style_whose_value_hides_or_may_hide_is_unclear(style):
    assert page_verdict(_page(f"<body><div style='{style}'><p>{GONE}</p></div>")) == "unclear"
