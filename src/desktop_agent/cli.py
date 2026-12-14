"""Typer CLI entrypoint for the Autonomous Desktop Agent."""

from __future__ import annotations

import json
import time
import urllib.request
from pathlib import Path
from typing import Any, Optional

import typer
import uvicorn
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from desktop_agent.config import load_config
from desktop_agent.core.orchestrator import run_task
from desktop_agent.core.safety import SafetyController
from desktop_agent.logging_utils import format_event_human, list_runs, load_run_events
from desktop_agent.perception import screen, uia, windows
from desktop_agent.ui.hud import StatusHUD
from desktop_agent.ui.web_server import create_app

app = typer.Typer(help="Autonomous Windows Desktop Agent CLI")
console = Console()


@app.command()
def run(
    task: str = typer.Argument(..., help="Natural language task for the desktop agent to accomplish."),
    provider: Optional[str] = typer.Option(None, help="Override LLM provider: gemini | ollama | openai | anthropic"),
    model: Optional[str] = typer.Option(None, help="Override model name."),
    mode: Optional[str] = typer.Option(None, help="Autonomy mode: autonomous | supervised"),
    max_try: Optional[int] = typer.Option(None, help="Max retries when stuck before exiting."),
    no_hud: bool = typer.Option(False, "--no-hud", help="Disable the floating Status HUD."),
    config_path: str = typer.Option("config.yaml", help="Path to config.yaml"),
) -> None:
    """Run an autonomous desktop task."""
    cfg = load_config(config_path)
    if provider:
        cfg.llm.provider = provider  # type: ignore[assignment]
    if model:
        cfg.llm.model = model
    if mode:
        cfg.agent.mode = mode  # type: ignore[assignment]
    if max_try is not None:
        cfg.agent.max_try = max_try

    console.print(
        Panel.fit(
            f"[bold cyan]Task:[/bold cyan] {task}\n"
            f"[bold]Provider:[/bold] {cfg.llm.provider} ({cfg.llm.model}) | "
            f"[bold]Mode:[/bold] {cfg.agent.mode}\n"
            f"[dim]Emergency Kill-Switch: {cfg.safety.kill_hotkey} or move mouse to top-left (0,0)[/dim]",
            title="Autonomous Desktop Agent",
        )
    )

    safety = SafetyController(
        agent_cfg=cfg.agent,
        safety_cfg=cfg.safety,
        confirm_prompt=lambda name, args: typer.confirm(
            f"[SUPERVISED] Allow {name} with args {json.dumps(args)}?", default=False
        ),
    )

    hud: Optional[StatusHUD] = None
    if cfg.ui.enable_hud and not no_hud:
        hud = StatusHUD(safety=safety, task=task)
        hud.start()

    def _on_event(ev: dict[str, Any]) -> None:
        etype = ev.get("type")
        step = ev.get("step", 0)
        if etype == "observation":
            win = ev.get("active_window") or "Desktop"
            console.print(f"[dim]Step {step}[/dim] Observing [cyan]{win}[/cyan] ({ev.get('ui_element_count', 0)} UI elements)")
            if hud:
                hud.update(f"Step {step} | Observing", str(win))
        elif etype == "llm_response":
            thought = ev.get("thought")
            if thought:
                console.print(f"[bold yellow]Thought:[/bold yellow] {thought}")
            for tc in ev.get("tool_calls", []):
                console.print(f"  [green]-> {tc['name']}[/green]({json.dumps(tc['args'], ensure_ascii=False)})")
                if hud:
                    hud.update(f"Step {step} | {tc['name']}", json.dumps(tc["args"]))
        elif etype == "tool_result":
            ok = ev.get("result", {}).get("ok", True)
            style = "dim" if ok else "red"
            console.print(f"  [{style}]<- {ev.get('tool')}: {json.dumps(ev.get('result'), ensure_ascii=False)[:240]}[/{style}]")
        elif etype == "stopped":
            console.print(f"[bold red]STOPPED:[/bold red] {ev.get('reason')}")

    def _ask_user(q: str) -> str:
        if hud:
            hud.update("Waiting for input...", q)
        return console.input(f"\n[bold magenta]Agent asks:[/bold magenta] {q}\n> ")

    try:
        result = run_task(
            task=task,
            config=cfg,
            on_event=_on_event,
            ask_user_callback=_ask_user,
            safety=safety,
        )
    finally:
        if hud:
            hud.close()

    console.print(
        Panel(
            f"[bold]Status:[/bold] {result['status']}\n"
            f"[bold]Steps:[/bold] {result['steps']}\n"
            f"[bold]Summary:[/bold] {result['summary']}\n"
            f"[dim]Run log: {result['run_dir']}[/dim]",
            title="Run Complete",
            border_style="green" if result["status"] == "success" else "red",
        )
    )


@app.command()
def ui(
    host: Optional[str] = typer.Option(None, help="Host interface to bind."),
    port: Optional[int] = typer.Option(None, help="Port to listen on."),
    config_path: str = typer.Option("config.yaml", help="Path to config.yaml"),
) -> None:
    """Launch the local FastAPI control dashboard & QR-paired mobile remote."""
    cfg = load_config(config_path)
    bind_host = host or cfg.ui.web_host
    bind_port = port or cfg.ui.web_port
    cfg.ui.web_port = bind_port
    fastapi_app = create_app(cfg)
    mobile_url = fastapi_app.state.dashboard.mobile_url
    console.print(f"Desktop Dashboard: [link=http://127.0.0.1:{bind_port}]http://127.0.0.1:{bind_port}[/link]")
    console.print(f"Mobile Companion:  [link={mobile_url}]{mobile_url}[/link]")
    try:
        import qrcode

        qr = qrcode.QRCode(border=1)
        qr.add_data(mobile_url)
        qr.make(fit=True)
        qr.print_ascii(invert=True)
    except Exception:
        pass
    uvicorn.run(fastapi_app, host=bind_host, port=bind_port, log_level="info")


@app.command()
def doctor(config_path: str = typer.Option("config.yaml", help="Path to config.yaml")) -> None:
    """Verify Windows perception, UI Automation, screen capture, and LLM configuration."""
    cfg = load_config(config_path)
    windows.enable_dpi_awareness()

    table = Table(title="Autonomous Desktop Agent — Diagnostics")
    table.add_column("Check", style="cyan")
    table.add_column("Status", style="bold")
    table.add_column("Details")

    t0 = time.perf_counter()
    try:
        shot = screen.capture_screen(
            monitor_index=cfg.perception.monitor_index,
            max_width=cfg.perception.max_width,
            som_elements=None,
        )
        dt_cap = (time.perf_counter() - t0) * 1000
        table.add_row(
            "Screen Capture (mss)",
            "[green]OK[/green]",
            f"{shot.native_width}x{shot.native_height} -> {shot.image_width}x{shot.image_height} ({dt_cap:.0f} ms)",
        )
    except Exception as exc:
        table.add_row("Screen Capture (mss)", "[yellow]LOCKED/UNAVAILABLE[/yellow]", str(exc))

    active = windows.get_active_window()
    table.add_row(
        "Active Window (Win32)",
        "[green]OK[/green]" if active else "[yellow]WARN[/yellow]",
        f"{active.title} ({active.process_name})" if active else "No active window",
    )

    t1 = time.perf_counter()
    elems = uia.inspect_active_ui(hwnd=active.hwnd if active else None, max_elements=25)
    dt_uia = (time.perf_counter() - t1) * 1000
    table.add_row(
        "UI Automation (UIA)",
        "[green]OK[/green]" if elems else "[yellow]EMPTY[/yellow]",
        f"{len(elems)} interactive elements ({dt_uia:.0f} ms)",
    )

    api_key = cfg.resolve_api_key()
    key_ok = bool(api_key) if cfg.llm.provider != "ollama" else True
    table.add_row(
        f"LLM Config ({cfg.llm.provider})",
        "[green]OK[/green]" if key_ok else "[red]MISSING KEY[/red]",
        f"model={cfg.llm.model}, key={'set' if api_key else 'unset'}",
    )

    # Check if local Ollama is reachable
    ollama_url = "http://localhost:11434/api/tags"
    try:
        with urllib.request.urlopen(ollama_url, timeout=1.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            models = [m.get("name") for m in data.get("models", [])]
            table.add_row("Local Ollama ($0)", "[green]RUNNING[/green]", f"Models: {', '.join(models[:5]) or 'none pulled'}")
    except Exception:
        table.add_row("Local Ollama ($0)", "[dim]NOT RUNNING[/dim]", "Optional zero-cost local LLM server")

    console.print(table)


@app.command()
def runs(config_path: str = typer.Option("config.yaml", help="Path to config.yaml")) -> None:
    """List recorded agent runs."""
    cfg = load_config(config_path)
    items = list_runs(cfg.logging.runs_dir)
    if not items:
        console.print("No runs recorded yet.")
        return
    table = Table(title="Recorded Runs")
    table.add_column("Run ID", style="cyan")
    table.add_column("Status")
    table.add_column("Steps")
    table.add_column("Task")
    for item in items[:20]:
        table.add_row(
            item.get("run_id", ""),
            item.get("status", "running"),
            str(item.get("steps_taken", "-")),
            (item.get("task", "") or "")[:60],
        )
    console.print(table)


@app.command()
def replay(
    run_id: str,
    raw: bool = typer.Option(False, "--raw", help="Print raw JSON events instead of human-readable logs."),
    config_path: str = typer.Option("config.yaml", help="Path to config.yaml"),
) -> None:
    """Print the step-by-step trace for a saved run."""
    cfg = load_config(config_path)
    run_dir = Path(cfg.logging.runs_dir) / run_id
    events = load_run_events(run_dir)
    if not events:
        console.print(f"[red]No events found for run {run_id}[/red]")
        raise typer.Exit(1)
    for ev in events:
        if raw:
            console.print(f"[cyan]Step {ev.get('step')}[/cyan] [bold]{ev.get('type')}[/bold] {json.dumps(ev, ensure_ascii=False)[:220]}")
        else:
            line = format_event_human(ev)
            if line:
                console.print(line)


if __name__ == "__main__":
    app()
