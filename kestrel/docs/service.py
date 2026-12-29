"""Tie the document engine together: resolve a config, render HTML then PDF, write the file, and
record a doc_render row with its page count and defaults_used flag. The page-count guard warns when
the result exceeds settings.docs.max_pages and points at optional slots to hide."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from kestrel import paths
from kestrel.config import Settings
from kestrel.db.models import DocRender, Opportunity, Org
from kestrel.docs.catalog import MasterCatalog, RenderDoc, load_catalog, resolve
from kestrel.docs.render import filename_for, render_html, render_pdf
from kestrel.docs.stored_pdf import Page, StoredPdf, current_pdf, digest_in, digest_of

# Without an opportunity there is no target org, so the filename says so instead of borrowing the
# operator's OWN employer from the first roles block (which is what an earlier cut did, and which
# put the current employer's name on every general-purpose PDF).
_GENERAL_ORG = "General"
_KIND_LABEL = {"resume": "Resume", "capability_statement": "Capability"}


@dataclass
class RenderResult:
    doc_render_id: int
    filename: str
    pdf_path: str
    page_count: int
    over_page_limit: bool
    defaults_used: bool
    html: str
    hide_suggestions: list = None  # optional slots currently shown, to try hiding when over-limit


async def _target_org_role(
    session: AsyncSession, catalog: MasterCatalog, opportunity_id: int | None
) -> tuple[str, str]:
    """The `{Org}` and `{RoleSlug}` of SPEC-MODULES 1.4 are the TARGET organization and the role
    being pursued, taken from the opportunity. Never the operator's own employer: that name comes
    from the resume's roles blocks and belongs in no filename, confidential mode or not."""
    kind_label = _KIND_LABEL.get(catalog.master.doc_kind, "Document")
    if opportunity_id is None:
        return _GENERAL_ORG, kind_label
    opp = await session.get(Opportunity, opportunity_id)
    if opp is None:
        return _GENERAL_ORG, kind_label
    org = await session.get(Org, opp.org_id) if opp.org_id else None
    org_name = (org.name if org else None) or opp.org_name or _GENERAL_ORG
    return org_name, opp.title or kind_label


def _hide_suggestions(catalog, config: dict) -> list[str]:
    """Optional slots that are currently rendered (not already 'hide'); candidates to drop when the
    document runs over the page limit. Ranking by model confidence is deferred (P3 returns none)."""
    chosen = config.get("slots") or {}
    return [
        sl.key
        for sl in catalog.all_slots()
        if sl.optional and chosen.get(sl.key, sl.default_variant_key) != "hide"
    ]


def printed_page(settings: Settings, catalog: MasterCatalog, config: dict | None,
                 ) -> tuple[RenderDoc, str]:
    """(document, HTML) a config prints now: the person's current text, header and look, with the
    employer hidden when the config or confidential mode says so."""
    config = dict(config or {})
    config["redact_orgs"] = bool(config.get("redact_orgs") or settings.confidential_mode)
    doc = resolve(catalog, config)
    return doc, render_html(doc)


def page_changed(settings: Settings, catalog: MasterCatalog, render: DocRender) -> bool | None:
    """Whether the page would print differently from the stored PDF. Decided by the page itself,
    never by which edit was made, so no edit can be missed. None: the file does not say."""
    made_from = digest_in(render.pdf_path)
    if made_from is None:
        return None
    return made_from != digest_of(printed_page(settings, catalog, render.config)[1])


async def download_name(session: AsyncSession, catalog: MasterCatalog, header: dict,
                        opportunity_id: int | None) -> str:
    """The file name a document is offered under now, never the one it was first made with."""
    return filename_for(header, *await _target_org_role(session, catalog, opportunity_id))


async def render_document(
    session: AsyncSession,
    settings: Settings,
    master_id: int,
    *,
    config: dict,
    opportunity_id: int | None = None,
    defaults_used: bool = False,
    rationale: dict | None = None,
) -> RenderResult | None:
    catalog = await load_catalog(session, master_id)
    if catalog is None:
        return None
    printed: dict = {}

    async def page(s: AsyncSession, _row) -> Page | None:
        now = await load_catalog(s, master_id)
        if now is None:
            return None
        doc, printed["html"] = printed_page(now.settings, now, config)
        # A configured variant key that does not exist is substituted with the slot default. That
        # is a fallback, so flag it (defaults_used) rather than render it silently (hard rule 2,
        # SPEC 1.3).
        printed["defaults_used"] = defaults_used or bool(doc.unresolved)
        return Page(printed["html"], await download_name(s, now, doc.header, opportunity_id))

    def new_row() -> DocRender:
        return DocRender(
            opportunity_id=opportunity_id, doc_master_id=master_id, config=dict(config),
            rationale=rationale or {}, template=config.get("layout"),
            defaults_used=printed["defaults_used"],
        )

    made = await current_pdf(session, DocRender, None, folder=paths.documents_dir(), page=page,
                             print_pdf=render_pdf, new_row=new_row)
    if made is None:
        return None
    if made.data is None:
        raise OSError("the documents folder is not Kestrel's own")
    over = (made.page_count or 0) > settings.docs.max_pages
    return RenderResult(
        doc_render_id=made.row_id,
        filename=made.name,
        pdf_path=str(made.path),
        page_count=made.page_count or 0,
        over_page_limit=over,
        defaults_used=printed["defaults_used"],
        hide_suggestions=_hide_suggestions(catalog, config) if over else [],
        html=printed["html"],
    )


async def refresh_pdf(
    session: AsyncSession, settings: Settings, render: DocRender
) -> StoredPdf | None:
    """The PDF for this render's CURRENT picks: the stored one when it is of the page as it is
    now, else a new print of it, from the same resolve() and render_html() the preview uses
    (stored_pdf.current_pdf). The settings are read again with the page, because the caller's
    can be older than the page. Returns None when the document the render came from no longer
    exists. A render failure (no browser) propagates so the caller can say so."""

    async def page(s: AsyncSession, row: DocRender) -> Page | None:
        catalog = await load_catalog(s, row.doc_master_id)
        if catalog is None:
            return None
        doc, html = printed_page(catalog.settings, catalog, row.config)
        return Page(html, await download_name(s, catalog, doc.header, row.opportunity_id))

    made = await current_pdf(session, DocRender, render.id, folder=paths.documents_dir(),
                             page=page, print_pdf=render_pdf)
    if made is not None:
        await session.refresh(render)
    return made
