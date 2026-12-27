"""In-app announcements (WP-22): fixed text shipped with the build, never fetched.

Kestrel never phones home, so an announcement is a code constant keyed by id. Dismissing one
stores its id in a setting row on this install; a future announcement has a new id and shows
again. This is the only registry: add an entry here, do not add a second banner system."""

from __future__ import annotations

from kestrel.services import unfinished
from kestrel.web.flash import FLASH_MESSAGES

# Empty on purpose: the refreshed-look notice (D-UI-82) was removed once the redesign shipped
# (D-UI-157). Add {"id": ..., "text": ...} here for a future notice; the route and the Today
# slot already handle it.
ANNOUNCEMENTS: tuple[dict[str, str], ...] = ()

DISMISSED_KEY = "ui.announcements_dismissed"


# The one announcement that depends on this install's state (D-LLM-9): an upgraded local install
# is told once that Kestrel now uses a model that answers without thinking out loud.
MODEL_UPGRADE_ID = "model-upgrade"


def model_upgrade_notice(gb: float) -> dict[str, object]:
    return {
        "id": MODEL_UPGRADE_ID,
        "text": ("Kestrel now uses a model that answers without thinking out loud. "
                 f"About {gb:.1f} GB to download. Your current models stay installed."),
        "action": {"label": "Download", "post": "/announcements/model-upgrade/download"},
    }


# The privacy notice of 0.7.7 (D-REL-41, D-PRIV-795): installs that had online models switched on
# with a saved key are told once what the provider reads sent before this version. While their
# acceptance predates the current disclosure (online paused), it links to Settings > Hosted, where
# the updated text is ticked again; the Models page carries the same link (REVIEW_HREF).
PROVIDER_READS_ID = "provider-reads-0.7.7"
REVIEW_HREF = "/settings/hosted/review"
PROVIDER_READS_TEXT = (
    "About online models: before 0.7.7, your saved key went to the provider that issued it, for "
    "balance and model-list checks, on page load and about every 5 minutes while the app was "
    "open. No job, resume or profile data was ever sent. As of 0.7.7 these checks run only when "
    "online models are in use, and the disclosure now names them."
)
PROVIDER_READS_PAUSED = (
    " Online scoring is paused until you review and accept the updated disclosure."
)


def provider_reads_notice(settings) -> dict[str, object] | None:
    """The notice for this install, or None when it does not apply: online models switched on
    (the stale tick counts, since every upgrader has one) and a key saved for an online service.
    The pause sentence and the button are chosen in the same statement, from the stored rows."""
    from kestrel.config import disclosure_reaccept_needed
    from kestrel.llm import providers as prov

    if not settings.llm.hosted_mode.enabled:
        return None
    if not any(bool(b.api_key) or prov.secret_present(b.api_key_env)
               for b in prov.external_backends(settings).values()):
        return None
    if disclosure_reaccept_needed(settings):
        return {
            "id": PROVIDER_READS_ID,
            "text": PROVIDER_READS_TEXT + PROVIDER_READS_PAUSED,
            "link": {"label": "Review and re-accept", "href": REVIEW_HREF},
        }
    return {"id": PROVIDER_READS_ID, "text": PROVIDER_READS_TEXT}


# The privacy notice of 0.7.9 (D-PRIV-36303, issue 363): since 0.4.0 the Quick screen request
# carried a short form of the profile, and the Full review request the job history and the pay
# recorded on similar jobs, while the disclosure named neither. Every install that ever ticked
# the disclosure is told once; while that tick predates the new wording (online paused), it links
# to the review page like the provider-reads notice. The facts were checked against the 0.4.0
# prompts (triage.v1 PROFILE_COMPACT; evaluate.v1 seen count, ghost score, comp_intel_summary).
SENDS_NAMED_ID = "sends-named-0.7.9"
SENDS_NAMED_TEXT = (
    "Before 0.7.9, Kestrel didn't say it sends your profile summary, job history and recorded "
    "pay to online models. It does now."
)
SENDS_NAMED_PAUSED = " Approve to turn online models back on."


def sends_named_notice(settings) -> dict[str, object] | None:
    """The notice for this install, or None when online models were never accepted. Read from the
    stored rows only; the pause sentence and the link come from the same reading, and only while
    online models are switched on: a person who switched them off is not asked to turn them on.
    An acceptance withdrawn since (the Other service address changed) still counts: what earlier
    versions sent was sent, so the plain notice shows (D-PRIV-36802)."""
    from kestrel.config import disclosure_reaccept_needed, ever_ticked

    if not ever_ticked(settings):
        return None
    if disclosure_reaccept_needed(settings):
        return {
            "id": SENDS_NAMED_ID,
            "text": SENDS_NAMED_TEXT + SENDS_NAMED_PAUSED,
            "link": {"label": "Review and approve", "href": REVIEW_HREF},
        }
    return {"id": SENDS_NAMED_ID, "text": SENDS_NAMED_TEXT}


# Work waits for a service of the person's own (issue 321, review round 2): which one, that
# nothing was sent, and where to go. It cannot be dismissed: it goes when the service is
# connected, or when another model is chosen for the step.
SERVICE_HELD_ID = "service-held"


def service_held_notice(settings) -> dict[str, object] | None:
    """The notice while a step names a held service of the person's own, else None. Read from
    the stored steps and the private store only; nothing is sent or changed."""
    from kestrel.llm import consent
    from kestrel.services.other_service import backend_label

    # The steps the scheduled pipeline sends on (a Deeper read is confirmed item by item). A
    # step on this computer names no service, so it is never held.
    for tier in ("tier1", "tier2", "trigger"):
        tcfg = settings.llm.tiers.get(tier)
        why = consent.step_held(settings, (tier,))
        if tcfg is not None and why is not None:
            return {
                "id": SERVICE_HELD_ID, "sticky": True,
                "text": f"Work for {backend_label(tcfg.backend)} is waiting. "
                        f"Nothing was sent. {why}",
                "link": {"label": "Open Models" if why == consent.SERVICE_GONE
                         else "Connect on Models", "href": "/models"},
            }
    return None


# A restore or a clear that was stopped part way (D-DATA-40111): which data this is now, said
# until it is closed. The word is the row `kestrel.services.unfinished.NOTICE_KEY`; closing the
# notice removes that row, so the next stop is said again.
STOPPED_ID = "stopped-work"
STOPPED_TEXT = {
    unfinished.RESTORED: ("A restore was interrupted. Kestrel has now finished it, so this is the "
                          "backup's data."),
    unfinished.KEPT: ("A restore was interrupted before it changed anything. Your data is as it "
                      "was."),
    unfinished.WAITING: ("A restore was interrupted and some files could not be replaced yet. "
                         "Restart Kestrel to finish it."),
    unfinished.PARTLY: ("A restore was interrupted and could not be finished. The database is the "
                        "backup's, but some files may still be the ones from before it. Restore "
                        "the backup again."),
    unfinished.RESET_FINISHED: FLASH_MESSAGES["reset_finished"],
    unfinished.RESET_FILES_IN_USE: FLASH_MESSAGES["reset_files_in_use"],
}


def stopped_notice(said: object) -> dict[str, object] | None:
    text = STOPPED_TEXT.get(said) if isinstance(said, str) else None
    return {"id": STOPPED_ID, "text": text} if text else None


def known_ids() -> set[str]:
    return {a["id"] for a in ANNOUNCEMENTS} | {MODEL_UPGRADE_ID, PROVIDER_READS_ID, SENDS_NAMED_ID}


def pending(dismissed: list[str]) -> dict[str, str] | None:
    """The first announcement the user has not dismissed, else None."""
    for a in ANNOUNCEMENTS:
        if a["id"] not in dismissed:
            return a
    return None
