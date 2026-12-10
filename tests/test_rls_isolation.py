"""Tenant isolation at the database level: the tenant_isolation policy + the app.site_id session setting."""
from __future__ import annotations

from sqlalchemy import text

import pytest

from helpers import application_payload, issue_captcha, submit


def test_rls_boxes_a_site_scoped_session_into_its_own_rows(client, site, make_site, rls, sms_sender):
    other = make_site()
    payload = application_payload(client, site["headers"], sms_sender, **issue_captcha(site))
    assert submit(client, site, payload).status_code == 201

    from app.db import session_scope

    with session_scope() as db:
        db.execute(text(f'SET LOCAL ROLE "{rls}"'))
        visibles = db.execute(text("SELECT DISTINCT site_id FROM membership_applications")).scalars().all()
    assert other["site_id"] not in visibles

    with session_scope() as db:
        db.execute(text(f'SET LOCAL ROLE "{rls}"'))
        db.execute(text("SELECT set_config('app.site_id', :s, true)"), {"s": str(site["site_id"])})
        own = db.execute(text("SELECT count(*) FROM membership_applications WHERE site_id = :s"),
                         {"s": site["site_id"]}).scalar_one()
        foreign = db.execute(text("SELECT count(*) FROM membership_applications WHERE site_id = :s"),
                             {"s": other["site_id"]}).scalar_one()
    assert own == 1, "the owning site still sees its application"
    assert foreign == 0, "a site-scoped session must not see another site's application"
