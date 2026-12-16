"""Project lifecycle commands that act on an AgentFox account."""

from __future__ import annotations

from urllib.parse import quote

import typer
from rich.markup import escape

from agentfox.apps.cli.commands._shared import console


def disconnect(
    project: str = typer.Argument(..., help="Project root or repository to disconnect."),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Skip the confirmation prompt (for scripts and CI)."
    ),
) -> None:
    """Disconnect a project from your account.

    Takes the project's agents off Agents and the map, revokes their tool permissions
    and empties their guardrails. The guardrails are recorded so they can be restored
    after the project is connected again; traffic, findings and the audit trail are kept.
    """
    from agentfox.apps.cli import account as _account

    account = _account.use(console)
    if account is None:
        console.print(
            "[red]disconnect needs an AgentFox account[/] — run `agentfox login`, "
            "or connect this repository with `agentfox init --key …`."
        )
        raise typer.Exit(2)

    console.print(f"[bold]Disconnect {escape(project)}?[/]")
    console.print("  its agents leave Agents and the map")
    console.print("  their guardrails are emptied and tool permissions revoked")
    console.print("  guardrails are kept to restore after reconnecting; history is kept")
    try:
        confirmed = yes or typer.confirm("Disconnect it?", default=False)
    except typer.Abort:
        console.print(
            "\n[yellow]nothing disconnected[/]: no answer to the prompt. "
            "Pass --yes to disconnect without asking (scripts and CI)."
        )
        raise typer.Exit(1) from None
    if not confirmed:
        console.print("[yellow]nothing disconnected[/]")
        raise typer.Exit(1)

    try:
        out = account.delete(f"/api/projects/{quote(project, safe='')}")
    except _account.AccountError as exc:
        _account.fail(console, exc)

    removed = [str(a) for a in out.get("removed") or []]
    restorable = [str(a) for a in out.get("restorable") or []]
    console.print(f"[green]✓[/] disconnected [bold]{escape(project)}[/]")
    console.print(
        "  agents removed  " + (", ".join(escape(a) for a in removed) if removed else "—")
    )
    console.print(
        "  restorable      " + (", ".join(escape(a) for a in restorable) if restorable else "none")
    )
    if restorable:
        console.print(
            "  after reconnecting, POST /api/agents/<agent>/restore-guardrails puts them back"
        )


def register(app: typer.Typer) -> None:
    """Attach project lifecycle commands as top-level verbs."""
    app.command(name="disconnect")(disconnect)
