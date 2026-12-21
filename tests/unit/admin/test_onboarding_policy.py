"""Verify Country Admin checklist drafts and evidence alternatives."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.modules.admin.onboarding_policy import AdminEvidenceChecklist


def test_country_drafts_express_identity_alternatives() -> None:
    """Keep local ID options distinct and avoid requiring every alternative."""
    path = Path(__file__).resolve().parents[3] / "docs/backend/country-admin-policy-drafts.json"
    drafts = json.loads(path.read_text(encoding="utf-8"))
    assert set(drafts) == {"NP", "AE", "VN", "KH"}
    policies = {country: AdminEvidenceChecklist.model_validate(data) for country, data in drafts.items()}
    nepal = policies["NP"]
    assert not nepal.documents
    assert len(nepal.one_of) == 1
    assert {option.code for option in nepal.one_of[0].options} == {
        "NP_CITIZENSHIP_CERTIFICATE", "NP_NATIONAL_ID", "NP_PASSPORT",
    }
    assert [entry.code for entry in policies["AE"].documents] == ["AE_EMIRATES_ID"]
    assert all(
        not entry.document_number_required
        for policy in policies.values()
        for entry in policy.documents + [option for group in policy.one_of for option in group.options]
    )


@pytest.mark.parametrize("payload", [
    {},
    {"one_of": [{"code": "IDENTITY", "label": "ID", "options": [
        {"code": "PASSPORT", "label": "Passport"},
    ]}]},
    {
        "documents": [{"code": "PASSPORT", "label": "Passport"}],
        "one_of": [{"code": "IDENTITY", "label": "ID", "options": [
            {"code": "PASSPORT", "label": "Passport"}, {"code": "NATIONAL_ID", "label": "National ID"},
        ]}],
    },
])
def test_invalid_evidence_rules_are_rejected(payload: dict[str, object]) -> None:
    """Reject empty, single-option, and overlapping evidence rules."""
    with pytest.raises(ValidationError):
        AdminEvidenceChecklist.model_validate(payload)
