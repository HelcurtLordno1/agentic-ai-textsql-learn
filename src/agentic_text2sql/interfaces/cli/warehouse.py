"""Opt-in MySQL entry points usable with any local SELECT-only catalog."""

from pathlib import Path
from typing import Annotated

import typer
from pydantic import TypeAdapter

from agentic_text2sql.adapters.llm.ollama_provider import OllamaProvider
from agentic_text2sql.adapters.mysql import MySQLClient, MySQLTarget
from agentic_text2sql.layer2_grounding.mysql_catalog import inspect_mysql
from agentic_text2sql.layer2_grounding.value_index import build_mysql_value_index
from agentic_text2sql.layer2_grounding.warehouse_context import WarehouseContext
from agentic_text2sql.layer2_grounding.warehouse_evidence import (
    DomainTerm,
    WarehouseEvidence,
    profile_warehouse,
)
from agentic_text2sql.layer2_grounding.warehouse_grounding import WarehouseGrounder
from agentic_text2sql.layer2_grounding.warehouse_relations import (
    Relationship,
    RelationshipProfile,
    admitted_profile,
    profile_mysql_relationships,
)
from agentic_text2sql.layer4_validation.mysql_policy import MySQLSafetyPolicy
from agentic_text2sql.layer6_application.warehouse_service import (
    WarehouseArm,
    WarehouseQueryService,
)
from agentic_text2sql.settings import Settings

app = typer.Typer(no_args_is_help=True, help="Read-only local MySQL warehouse tooling.")
TargetFile = Annotated[Path, typer.Option("--target", exists=True, dir_okay=False)]


def _client(target: Path) -> MySQLClient:
    return MySQLClient(TypeAdapter(MySQLTarget).validate_json(target.read_bytes()))


@app.command()
def inspect(target: TargetFile) -> None:
    """Print the native catalog visible to the SELECT-only account."""
    typer.echo(inspect_mysql(_client(target)).model_dump_json(indent=2))


@app.command()
def profile(target: TargetFile, snapshot_id: str) -> None:
    """Print bounded candidate-relationship evidence for a known data snapshot."""
    client = _client(target)
    typer.echo(
        profile_mysql_relationships(client, inspect_mysql(client), snapshot_id).model_dump_json(
            indent=2
        )
    )


@app.command("build-evidence")
def build_evidence(
    target: TargetFile,
    snapshot_id: str,
    dictionary: Annotated[Path | None, typer.Option(exists=True, dir_okay=False)] = None,
) -> None:
    """Profile the snapshot and include optional independently sourced definitions."""
    client = _client(target)
    catalog = inspect_mysql(client)
    terms = (
        TypeAdapter(tuple[DomainTerm, ...]).validate_json(dictionary.read_bytes())
        if dictionary
        else ()
    )
    result = profile_warehouse(client, catalog, snapshot_id, dictionary=terms)
    typer.echo(result.model_dump_json(indent=2))


@app.command("build-value-index")
def build_value_index(
    target: TargetFile,
    output: Annotated[Path, typer.Option("--output")],
    max_values_per_column: Annotated[int, typer.Option("--max-values")] = 150,
) -> None:
    """Build an offline SQLite FTS5 cell-value index for instant literal grounding."""
    client = _client(target)
    catalog = inspect_mysql(client)
    stats = build_mysql_value_index(
        client, catalog, output, max_values_per_column=max_values_per_column
    )
    typer.echo(f"Indexed {stats['values']} values across {stats['columns']} columns -> {output}")


@app.command()
def validate(target: TargetFile, sql_file: Path) -> None:
    """Bind and preview read-only SQL on native MySQL without calling a model."""
    client = _client(target)
    policy = MySQLSafetyPolicy().evaluate(
        sql_file.read_text(encoding="utf-8"), inspect_mysql(client)
    )
    if not policy.allowed or policy.normalized_sql is None:
        typer.echo(policy.model_dump_json(indent=2))
        raise typer.Exit(1)
    typer.echo(client.preview(policy.normalized_sql).model_dump_json(indent=2))


@app.command()
def query(
    target: TargetFile,
    question: str,
    relations: Annotated[Path | None, typer.Option(exists=True, dir_okay=False)] = None,
    snapshot_id: Annotated[str | None, typer.Option()] = None,
    evidence: Annotated[Path | None, typer.Option(exists=True, dir_okay=False)] = None,
    agentic: Annotated[bool, typer.Option("--agentic")] = False,
) -> None:
    """Generate MySQL SQL from a question under the local model guard."""
    settings = Settings()
    if not settings.guarded_run or settings.ollama_num_gpu is None:
        typer.echo("Use a continuously monitored local wrapper with explicit num_gpu.", err=True)
        raise typer.Exit(1)
    client = _client(target)
    catalog = inspect_mysql(client)
    edges: tuple[Relationship, ...] = ()
    if relations:
        profile_result = RelationshipProfile.model_validate_json(relations.read_bytes())
        if profile_result.snapshot_id != snapshot_id:
            raise typer.BadParameter("Relation profile requires the same snapshot ID")
        edges = admitted_profile(catalog, profile_result)
    grounding: WarehouseContext | WarehouseGrounder
    arm: WarehouseArm
    if evidence:
        if relations or not snapshot_id:
            raise typer.BadParameter("Evidence requires its snapshot ID and no separate profile")
        bundle = WarehouseEvidence.model_validate_json(evidence.read_bytes())
        grounding = WarehouseContext(catalog, bundle, snapshot_id)
        arm = "native-agentic" if (agentic or settings.agentic_mode) else "native-evidence"
    else:
        grounding = WarehouseGrounder(catalog, profiled=edges)
        arm = "native-agentic" if (agentic or settings.agentic_mode) else "native-planned"
    with OllamaProvider(settings) as provider:
        result = WarehouseQueryService(provider, settings, client, catalog, grounding, arm=arm).run(
            question
        )
    typer.echo(result.model_dump_json(indent=2))
