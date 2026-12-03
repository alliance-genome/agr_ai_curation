"""Measure selected-publication storage on the same growing paper across 18 review saves."""

from random import Random
from statistics import median
from time import perf_counter
import tracemalloc

from sqlalchemy import text

from src.lib.validation_history import projection, selections, store
from src.lib.validation_history.runtime import capture_extraction
from src.lib.validation_review import validator_adapter  # noqa: F401 - Warm the publication boundary before timing.
from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope
from tests.integration.persistence.test_validation_history import migrated as migrated, scope as scope


def test_large_paper_publication_storage(scope):
    random = Random(1600)

    def record(index):
        return CuratableObjectEnvelope(
            object_id=f"record-{index}",
            object_type="fixture",
            payload={"evidence": random.randbytes(2048).hex()},
        )

    env = DomainEnvelope(
        envelope_id="large-paper",
        domain_pack_id="fixture",
        extracted_objects=[record(i) for i in range(84)],
    )
    env = capture_extraction(
        scope=scope,
        producer_id="fixture",
        typed=env.model_dump(mode="json"),
        envelope=env,
        provenance={"schema": "fixture"},
    )
    artifact_id = env.metadata["validation_history"]["artifact_id"]
    targets = [obj.metadata["validation_history"]["target_id"] for obj in env.extracted_objects[:18]]
    episode = selections.start_episode(
        scope,
        artifact_id,
        episode={
            "episode_id": "fixture",
            "reason": "review",
            "obligations": [{"target_id": tid, "mode": "extraction_only"} for tid in targets],
        },
    )
    sizes, save_ms, wal_bytes, versions = [], [], [], []
    # Physical allocation includes TOAST and indexes, rounded to database pages.
    relation_size = text("""
        select pg_total_relation_size('validation_bodies') + pg_total_relation_size('validation_facts')
             + pg_total_relation_size('validation_heads')
    """)
    publication_size = text("""
        select sum(octet_length(content::text)) from validation_bodies
        where sha256 = :sha or sha256 = (
            select content->>'checkpoint_sha256' from validation_bodies where sha256 = :sha
        )
    """)
    wal_difference = text("select pg_wal_lsn_diff(pg_current_wal_insert_lsn(), :start)")
    with store.SessionLocal() as db:
        initial_bytes = db.scalar(relation_size)
    peak = 0
    # Keep tracing between saves so live allocations from earlier decisions count.
    tracemalloc.start()
    try:
        for index, target in enumerate(targets):
            env.extracted_objects.append(record(84 + index))
            with store.SessionLocal() as db:
                start_lsn = db.scalar(text("select pg_current_wal_insert_lsn()"))
            tracemalloc.reset_peak()
            started = perf_counter()
            with store.SessionLocal.begin() as db:
                selections.decide_episode_in_transaction(
                    db,
                    scope,
                    artifact_id,
                    episode_id=episode,
                    operation_id=str(index),
                    actor={"type": "agent", "id": "supervisor"},
                    entries=[
                        {
                            "target_id": target,
                            "expected_version": 0,
                            "action": "accept",
                            "subject": "baseline",
                            "reason": "Fixture review",
                        }
                    ],
                )
                manifest = selections.manifest_in_transaction(db, scope, artifact_id, episode_id=episode)
                env = projection.pin_publication_in_transaction(
                    db,
                    scope,
                    artifact_id,
                    operation_id=str(index),
                    manifest=manifest,
                    envelope=env,
                    envelope_revision=index + 1,
                )
            save_ms.append(round((perf_counter() - started) * 1000))
            peak = max(peak, tracemalloc.get_traced_memory()[1])
            ref = env.metadata["selected_projection"]
            versions.append(
                (ref, store.canonical(env.model_dump(mode="json"))[0], store.canonical(manifest)[0])
            )
            with store.SessionLocal() as db:
                wal_bytes.append(int(db.scalar(wal_difference, {"start": start_lsn})))
                sizes.append(db.scalar(publication_size, {"sha": ref["body_sha256"]}))
    finally:
        tracemalloc.stop()

    with store.SessionLocal() as db:
        allocated_bytes = db.scalar(relation_size) - initial_bytes
    read_ms = []
    assert projection.latest_publication_reference(scope, artifact_id) == versions[-1][0]
    for ref, digest, manifest_digest in versions:
        started = perf_counter()
        exact, saved_manifest = projection.read_published_projection(
            scope, ref, finalized=ref == versions[-1][0]
        )
        read_ms.append(round((perf_counter() - started) * 1000))
        assert store.canonical(exact.model_dump(mode="json"))[0] == digest
        assert store.canonical(saved_manifest)[0] == manifest_digest
    print(
        f"publication JSON bytes: {sizes}; WAL bytes per save: {wal_bytes}; "
        f"total WAL bytes: {sum(wal_bytes)}; relation growth bytes: {allocated_bytes}; "
        f"save ms: {save_ms} (median {median(save_ms)}); peak traced bytes: {peak}; "
        f"read ms first/median/last: {read_ms[0]}/{median(read_ms)}/{read_ms[-1]}"
    )
    # Each incremental publication adds one 4 KiB evidence value and one decision.
    assert max(sizes[1:]) < 8192
    assert max(sizes[1:]) - min(sizes[1:]) < 512


def test_retirement_insertion_and_edit_do_not_copy_intervening_records(scope):
    from src.lib.validation_history.checkpoints import read_checkpoint_body, write_checkpoint_body
    from src.models.sql.validation_history import ValidationBody

    records = [{"id": index, "evidence": f"UNCHANGED {index}"} for index in range(100)]
    before = {"number": -0.0, "rows": [{"value": True}, {"retired": True}, *records, {"value": 1}]}
    after = {"number": 1e16, "rows": [{"value": 1}, *records, {"added": True}, {"value": 1.0}]}
    repeated = ["UNCHANGED even", "UNCHANGED odd"] * 150
    before["values"] = ["retired", *repeated, "old"]
    after["values"] = [*repeated, "new"]
    with store.SessionLocal.begin() as db:
        base = write_checkpoint_body(db, before, previous_sha=None)
        delta = write_checkpoint_body(db, after, previous_sha=base)
        assert "UNCHANGED" not in str(db.get(ValidationBody, delta).content["changes"])
        # These are the exact numeric representations previously returned by inline JSONB.
        for sha, expected in (
            (base, {**before, "number": 0.0}),
            (delta, {**after, "number": 10000000000000000}),
        ):
            assert store.snapshot_sha256(read_checkpoint_body(db, sha)) == store.snapshot_sha256(
                expected
            )

        # An imported full checkpoint is identified by the original input hash.
        # Its working copy has already made the JSONB round trip.
        imported = store.snapshot_sha256(before)
        db.add(ValidationBody(sha256=imported, content=before))
        db.flush()
        working = read_checkpoint_body(db, imported)
        continued = write_checkpoint_body(db, after, previous_sha=imported, previous_payload=working)
        assert read_checkpoint_body(db, continued) == read_checkpoint_body(db, delta)
