"""An upgrade can retire a custom agent without losing its history or blocking startup."""

from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import select

from src.lib.agent_studio.catalog_service import validate_active_agent_output_schemas
from src.lib.agent_studio.execution_revision_service import append_execution_revision
from src.lib.agent_studio.execution_snapshot import capture_execution_snapshot
from src.lib.agent_studio.system_agent_sync import sync_system_agents
from src.models.sql.agent import Agent, Project
from src.models.sql.agent_execution_revision import AgentExecutionRevision
from src.models.sql.curation_flow import CurationFlow
from src.models.sql.database import SessionLocal
from src.models.sql.user import User
from src.schemas.agent_execution_revision import initial_output_contract
from tests.unit.api.test_flows_api import _minimal_flow_definition_payload


def test_retire_only_active_custom_agents_with_the_removed_schema(historical_migration_database):
    config = Config(str(Path(__file__).resolve().parents[3] / "alembic.ini"))
    command.upgrade(config, "e1343a1b2c3d")
    retired_schema = "DiseaseValidationResult"
    cases = [
        ("ca_private", "private", retired_schema, True),
        ("ca_project", "project", retired_schema, True),
        ("ca_archived", "private", retired_schema, False),
        ("ca_resolver", "private", "OntologyTermValidationResult", True),
        ("ca_unknown", "private", "UnrelatedMissingSchema", True),
        ("disease_validation", "system", retired_schema, True),
    ]
    with SessionLocal.begin() as db:
        owner = User(auth_sub="migration-owner")
        project = Project(name="Shared agents")
        db.add_all([owner, project])
        db.flush()
        agents = {}
        for key, visibility, schema, active in cases:
            agent = Agent(
                agent_key=key, name=key, model_id="gpt-6.1-sol", instructions="Saved instructions",
                visibility=visibility, output_schema_key=schema, is_active=active,
                user_id=None if visibility == "system" else owner.id,
                project_id=project.id if visibility == "project" else None,
            )
            agents[key] = agent
            db.add(agent)
        db.flush()
        archived_at = agents["ca_archived"].updated_at
        private = agents["ca_private"]
        # Seed the historical output contract directly. Today's prompt builder
        # cannot regenerate a prompt for a schema that is no longer installed.
        snapshot = capture_execution_snapshot(db, private, initial_output_contract(None))
        private.template_source = "disease_validation"
        snapshot = snapshot.model_copy(update={
            "template_source": private.template_source,
            "output_contract": initial_output_contract(retired_schema),
        })
        revision = append_execution_revision(
            db, private, snapshot, user_id=owner.id, expected_revision_id=None,
        )
        revision_id = revision.id
        definition = _minimal_flow_definition_payload()
        definition["nodes"][1]["data"]["agent_id"] = private.agent_key
        flow = CurationFlow(user_id=owner.id, name="Saved workflow", flow_definition=definition)
        db.add(flow)
        db.flush()
        flow_id = flow.id
        with pytest.raises(RuntimeError, match="ca_private .* -> DiseaseValidationResult"):
            validate_active_agent_output_schemas(db)

    command.upgrade(config, "f1649a1b2c3d")

    with SessionLocal() as db:
        stored = {
            row.agent_key: row for row in db.scalars(select(Agent).where(Agent.agent_key.in_(agents)))
        }
        assert {key: row.is_active for key, row in stored.items()} == {
            "ca_private": False, "ca_project": False, "ca_archived": False,
            "ca_resolver": True, "ca_unknown": True, "disease_validation": True,
        }
        assert stored["ca_archived"].updated_at == archived_at
        assert stored["ca_private"].execution_revision_id == revision_id
        saved = db.get(AgentExecutionRevision, revision_id)
        assert saved.snapshot == snapshot.model_dump(mode="json")
        assert saved.fingerprint == snapshot.fingerprint()
        assert db.get(CurationFlow, flow_id).flow_definition == definition

        # Startup sync owns the system row. Only the unrelated invalid row blocks startup.
        sync_system_agents(db)
        assert not stored["disease_validation"].is_active
        with pytest.raises(RuntimeError, match="ca_unknown .* -> UnrelatedMissingSchema"):
            validate_active_agent_output_schemas(db)
        stored["ca_unknown"].is_active = False
        db.flush()
        validate_active_agent_output_schemas(db)
