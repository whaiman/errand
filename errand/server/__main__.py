import logging
import os
import secrets
from pathlib import Path

import psutil
import typer
import uvicorn
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from errand import __version__
from errand.core.config import SERVER_CONFIG_PATH, _secure_dump, load_server_config

app = typer.Typer(name="errandd", help="Errand Server Control Panel")
console = Console()

PID_FILE = Path.cwd() / "errandd.pid"


def _process_is_running(pid: int) -> bool:
    """Return True if a process with the given PID is alive."""
    try:
        proc = psutil.Process(pid)
        return bool(proc.status() != psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        return False


def _get_pid() -> int | None:
    if PID_FILE.exists():
        try:
            return int(PID_FILE.read_text())
        except ValueError:
            return None
    return None


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"errandd [cyan]v{__version__}[/cyan]")
        raise typer.Exit()


@app.callback()
def callback(
    version: bool | None = typer.Option(
        None,
        "--version",
        "-v",
        help="Show version and exit",
        callback=_version_callback,
        is_eager=True,
    ),
):
    """Errand Build Server Control Panel."""


@app.command()
def start(
    host: str | None = typer.Option(None, help="Override host from config"),
    port: int | None = typer.Option(None, help="Override port from config"),
    reload: bool = typer.Option(
        False, "--reload", help="Enable auto-reload (development)"
    ),
):
    """Start the build server daemon."""
    pid = _get_pid()
    if pid:
        if _process_is_running(pid):
            console.print(
                f"[bold red]Error:[/bold red] Server is already running (PID: {pid})"
            )
            raise typer.Exit(1)
            # Process doesn't exist, stale PID file
        PID_FILE.unlink(missing_ok=True)

    # Configure logging
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
    )

    # Set fixed epoch for reproducible builds
    os.environ["SOURCE_DATE_EPOCH"] = "1778616000"

    cfg = load_server_config()
    server_cfg = cfg.get("server", {})

    final_host = host or server_cfg.get("host", "0.0.0.0")
    final_port = port or server_cfg.get("port", 4444)

    if final_host not in ("127.0.0.1", "localhost", "::1"):
        console.print(
            Panel(
                "[bold red]WARNING:[/bold red] The server is bound to a "
                f"non-loopback address ([bold]{final_host}[/bold]).\n"
                "This service transmits the auth token and negotiates keys over "
                "PLAIN HTTP. Without a TLS-terminating reverse proxy or a VPN/"
                "SSH tunnel in front of it, an active network attacker can steal "
                "the auth token and man-in-the-middle every request.\n"
                "Put this behind TLS (nginx/Caddy), WireGuard, or an SSH tunnel "
                "before exposing it beyond localhost.",
                title="Security Warning",
                border_style="red",
                expand=False,
            )
        )

    PID_FILE.write_text(str(os.getpid()))
    console.print(
        Panel(
            f"[bold cyan]Errand Server v{__version__}[/bold cyan]\n"
            f"Endpoint: {final_host}:{final_port}\n"
            f"[dim]Logging enabled (Standard Output)[/dim]",
            title="Server Startup",
            expand=False,
        )
    )

    try:
        uvicorn.run(
            "errand.server.api.app:app",
            host=final_host,
            port=final_port,
            reload=reload,
            log_level="info",
        )
    finally:
        if PID_FILE.exists():
            PID_FILE.unlink()


@app.command()
def stop():
    """Stop the running build server."""
    pid = _get_pid()
    if not pid:
        console.print(
            "[bold yellow]Warning:[/bold yellow] No running server found (missing errandd.pid)."
        )
        return

    if not _process_is_running(pid):
        console.print(
            f"[bold yellow]Warning:[/bold yellow] Process {pid} is not running. Cleaning up PID file."
        )
        PID_FILE.unlink(missing_ok=True)
        return

    try:
        proc = psutil.Process(pid)
        proc.terminate()
        proc.wait(timeout=10)
        console.print(f"Server stopped (PID: [bold cyan]{pid}[/bold cyan])")
    except psutil.TimeoutExpired:
        proc.kill()  # force kill
        console.print(f"[bold yellow]Force-killed[/bold yellow] server (PID: {pid})")
    except psutil.NoSuchProcess:
        console.print(
            f"[bold yellow]Warning:[/bold yellow] Process {pid} already exited."
        )
    finally:
        PID_FILE.unlink(missing_ok=True)
    # try:
    #     os.kill(pid, signal.SIGTERM)
    #     console.print(f"Stopping server (PID: [bold cyan]{pid}[/bold cyan])...")
    #     if PID_FILE.exists():
    #         PID_FILE.unlink()
    # except OSError:
    #     console.print(
    #         f"[bold red]Error:[/bold red] Could not stop process {pid}. It might have already exited."
    #     )
    #     if PID_FILE.exists():
    #         PID_FILE.unlink()


@app.command()
def token(
    new: bool = typer.Option(
        False, "--new", help="Generate and save a fresh auth token"
    ),
):
    """View or regenerate the server authentication token."""
    cfg = load_server_config()

    if new:
        new_token = secrets.token_urlsafe(32)
        if "server" not in cfg:
            cfg["server"] = {}
        cfg["server"]["auth_token"] = new_token

        _secure_dump(cfg, SERVER_CONFIG_PATH)

        console.print("\n[bold green]New Token Generated and Saved![/bold green]")
        console.print(
            Panel(
                f"[bold yellow]{new_token}[/bold yellow]",
                title="Errand Auth Token",
                expand=False,
            )
        )
    else:
        current_token = cfg.get("server", {}).get("auth_token", "NOT_SET")
        console.print("\n[bold cyan]Current Auth Token:[/bold cyan]")
        console.print(
            Panel(
                f"[bold yellow]{current_token}[/bold yellow]",
                title="Errand Auth Token",
                expand=False,
            )
        )


@app.command()
def stats():
    """Show server status and metadata."""
    cfg = load_server_config()
    pid = _get_pid()
    is_running = bool(pid and _process_is_running(pid))

    table = Table(title="Errand Server Status", show_header=False, expand=False)
    table.add_row("Version", f"[cyan]{__version__}[/cyan]")
    table.add_row(
        "Status",
        (
            "[bold green]Running[/bold green]"
            if is_running
            else "[bold dim]Stopped[/bold dim]"
        ),
    )
    if is_running:
        table.add_row("PID", str(pid))
    table.add_row("Config Path", str(SERVER_CONFIG_PATH))
    table.add_row("Host", cfg.get("server", {}).get("host", "0.0.0.0"))
    table.add_row("Port", str(cfg.get("server", {}).get("port", 4444)))

    console.print(table)


def main():
    """Entry point for the errandd command."""

    app()


if __name__ == "__main__":
    main()
