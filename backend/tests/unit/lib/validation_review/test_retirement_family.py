"""Retirement membership uses typed references and the pack's supporting role."""
from src.lib.validation_review.record_retirement import _exclusive_support
from src.schemas.domain_envelope import CuratableObjectEnvelope, ObjectRef


def test_retirement_stops_at_current_referrers_and_independent_curatable_units():
    def record(name, role, *references):
        return CuratableObjectEnvelope(
            object_type="Record", object_id=name, object_role=role, payload={},
            object_refs=[ObjectRef(object_id=target) for target in references],
        )

    objects = {obj.object_id: obj for obj in [
        record("association", "curatable_unit", "mention", "other", "private"),
        record("second", "curatable_unit", "mention"),
        record("mention", "metadata_only", "quote"),
        record("quote", "metadata_only", "mention"),
        record("other", "curatable_unit", "other-note"),
        record("other-note", "metadata_only"),
        record("private", "metadata_only", "private-note"),
        record("private-note", "metadata_only", "private"),
    ]}

    def supporting(obj):
        return obj.object_role == "metadata_only"

    parents, links = _exclusive_support(objects, ["association"], supporting)
    assert parents == {"private": ["association"], "private-note": ["association"]}
    assert links == {"association": ["private"], "private": ["private-note"], "private-note": ["private"]}
    parents, links = _exclusive_support(objects, ["association", "second"], supporting)
    assert parents["mention"] == parents["quote"] == ["association", "second"]
    assert set(parents) == {"private", "private-note", "mention", "quote"}
    assert links["mention"] == ["quote"] and links["quote"] == ["mention"]
