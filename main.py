"""Cold mail CLI.

Usage:
    python main.py find [--query "ai agents"] [--limit 25]
    python main.py find-domain example.com
    python main.py add-csv leads.csv                  # email,company,domain,first_name,last_name,role
    python main.py send [--dry-run]
    python main.py check-replies
    python main.py followup [--dry-run]
    python main.py run [--dry-run]                    # = send + check-replies + followup
    python main.py status
    python main.py list [--status contacted]
"""
from __future__ import annotations

import csv
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import click
import yaml
from dotenv import load_dotenv

from src import lead_finder, portfolios as portfolio_mod, services as service_mod
from src.db import DB

load_dotenv()
CONFIG_PATH = Path(__file__).parent / "config.yaml"


def _cfg() -> dict:
    cfg = yaml.safe_load(CONFIG_PATH.read_text())
    # Portfolios live in portfolios.yaml; merge them into cfg so the email
    # writer (which reads cfg["sender"]["portfolios"]) keeps working.
    file_portfolios = portfolio_mod.load()
    if file_portfolios:
        cfg.setdefault("sender", {})["portfolios"] = file_portfolios
    return cfg


def _db(cfg: dict) -> DB:
    return DB(cfg["database"]["path"])


@click.group()
def cli():
    """Cold mail automation."""


# ---------------------------------------------------------------------------
# Discovery commands
# ---------------------------------------------------------------------------
@cli.command()
@click.option("--query", default="", help="Search query passed to YC directory")
@click.option("--limit", default=25, type=int, help="Per-source result limit")
def find(query: str, limit: int):
    """Discover leads from configured sources and store them as 'new'."""
    cfg = _cfg()
    db = _db(cfg)
    click.echo(f"Searching... (sources: {cfg['discovery']['sources']})")
    leads = lead_finder.find_leads(cfg, query=query, limit_per_source=limit)
    new_count = 0
    for ld in leads:
        before = db.get_lead_by_email(ld["email"])
        db.upsert_lead(**ld)
        if not before:
            new_count += 1
    click.echo(f"Found {len(leads)} emails ({new_count} new) and saved to DB.")


@cli.command("find-domain")
@click.argument("domain")
def find_domain(domain: str):
    """Find emails for a single domain (scrape + pattern guesses)."""
    cfg = _cfg()
    db = _db(cfg)
    leads = lead_finder.find_for_domain(domain, cfg)
    for ld in leads:
        db.upsert_lead(**ld)
    click.echo(f"Stored {len(leads)} candidate emails for {domain}.")
    for ld in leads:
        click.echo(f"  {ld['email']:40s}  ({ld.get('source')})")


@cli.command("find-daily")
@click.option("--service", "service_slug", default=None,
              help="Run for one specific service slug. Omit to run all enabled services.")
@click.option("--target", default=None, type=int,
              help="Override the service's own daily_email_target.")
@click.option("--smtp-probe", is_flag=True,
              help="Also do an SMTP RCPT TO probe (slower, often blocked by providers).")
def find_daily(service_slug: str | None, target: int | None, smtp_probe: bool):
    """Autonomous daily run — per service.

    With no flags, loops every enabled service in services.yaml and finds
    that service's daily_email_target verified client emails. Idempotent:
    if today's quota for a service is already met, that service is skipped.
    Each service writes its own CSV to output/daily_<service>_<date>.csv.
    """
    cfg = _cfg()
    db = _db(cfg)

    if service_slug:
        svc = service_mod.find(service_slug)
        if not svc:
            click.echo(f"No service with slug '{service_slug}'", err=True)
            sys.exit(1)
        services_to_run = [svc]
    else:
        services_to_run = service_mod.enabled()

    if not services_to_run:
        click.echo("No enabled services. Add one with: python main.py service add", err=True)
        sys.exit(1)

    today = datetime.now(timezone.utc).date().isoformat()
    out_dir = Path(__file__).parent / "output"
    out_dir.mkdir(exist_ok=True)

    overall = []
    for svc in services_to_run:
        slug = svc["slug"]
        svc_target = target if target is not None else int(svc.get("daily_email_target", 100))
        already = db.verified_added_today_count(service=slug)
        csv_path = out_dir / f"daily_{slug}_{today}.csv"

        click.echo(f"\n=== service: {slug} ===")
        if already >= svc_target:
            click.echo(f"Quota {svc_target} already met ({already} today). Skipping.")
            _write_daily_csv(db, csv_path, service=slug)
            overall.append({"service": slug, "target": svc_target, "before": already,
                            "added_this_run": 0, "total_today": already, "csv": str(csv_path)})
            continue

        click.echo(f"Have {already}/{svc_target} today; need {svc_target - already} more.")

        summary = lead_finder.discover_until_for_service(
            service=svc,
            target=svc_target - already,
            db=db,
            cfg=cfg,
            do_smtp_probe=smtp_probe,
            on_added=lambda p: click.echo(f"  + {p['email']:42s}  [{p.get('source')}]"),
        )

        _write_daily_csv(db, csv_path, service=slug)
        final = db.verified_added_today_count(service=slug)
        overall.append({
            "service": slug,
            "target": svc_target,
            "before": already,
            "added_this_run": summary["added"],
            "total_today": final,
            "csv": str(csv_path),
            "per_source": summary["per_source"],
            "verification_failures": summary["reasons"],
            "gemini_batches": summary.get("gemini_batches"),
            "gemini_error": summary.get("gemini_error"),
        })

    click.echo("\n" + json.dumps({"date": today, "services": overall}, indent=2))


def _write_daily_csv(db: "DB", csv_path: Path, service: str | None = None) -> None:
    """Write today's verified leads (optionally one service) to a CSV (overwrites)."""
    rows = db.verified_added_today(service=service)
    fields = ["email", "company", "domain", "first_name", "last_name", "role",
              "service", "source", "verified_method", "verified_at"]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k) or "" for k in fields})


# ---------------------------------------------------------------------------
# Service management
# ---------------------------------------------------------------------------
@cli.group()
def service():
    """Manage the services you're selling. Each service has its own ICP and quota."""


@service.command("list")
def service_list():
    """Show all services."""
    items = service_mod.load()
    if not items:
        click.echo("No services yet. Add one with: python main.py service add")
        return
    for s in items:
        status = "on " if s.get("enabled", True) else "off"
        click.echo(f"[{status}] [{s['slug']}] {s['name']}  (target {s.get('daily_email_target', 100)}/day)")
        click.echo(f"    pitch:    {s.get('pitch', '')}")
        kws = ", ".join(s.get("target_keywords") or []) or "-"
        traits = ", ".join(s.get("target_company_traits") or []) or "-"
        roles = ", ".join(s.get("target_roles") or []) or "-"
        click.echo(f"    keywords: {kws}")
        click.echo(f"    traits:   {traits}")
        click.echo(f"    roles:    {roles}")
        click.echo("")
    click.echo(f"{len(items)} service(s).")


@service.command("add")
@click.option("--name", prompt="Service name", help="Short name, e.g. 'Financial modeling for startups'")
@click.option("--pitch", prompt="One-line pitch", help="What you sell, in one sentence")
@click.option("--keywords", prompt="Target industries/keywords (comma-separated)", default="",
              help="e.g. 'SaaS, fintech, B2B'")
@click.option("--traits", prompt="Target company traits (comma-separated)", default="",
              help="e.g. 'pre-seed, 2-10 employees, raising funds'")
@click.option("--roles", prompt="Target buyer roles (comma-separated)", default="",
              help="e.g. 'Founder, CEO, CFO'")
@click.option("--daily-target", prompt="Daily email target", default=100, type=int)
@click.option("--slug", default="", help="Override the auto-generated slug")
def service_add(name, pitch, keywords, traits, roles, daily_target, slug):
    """Add a new service. Prompts for fields if not passed as flags."""
    entry = service_mod.add(
        name=name,
        pitch=pitch,
        target_keywords=[x.strip() for x in keywords.split(",") if x.strip()],
        target_company_traits=[x.strip() for x in traits.split(",") if x.strip()],
        target_roles=[x.strip() for x in roles.split(",") if x.strip()],
        daily_email_target=daily_target,
        slug=slug or None,
        enabled=True,
    )
    click.echo(f"Added [{entry['slug']}] {entry['name']}  (target {entry['daily_email_target']}/day)")


@service.command("remove")
@click.argument("slug")
def service_remove(slug):
    """Remove a service by slug."""
    if service_mod.remove(slug):
        click.echo(f"Removed {slug}")
    else:
        click.echo(f"No service with slug '{slug}'", err=True)
        sys.exit(1)


@service.command("show")
@click.argument("slug")
def service_show(slug):
    """Print one service as JSON."""
    s = service_mod.find(slug)
    if not s:
        click.echo(f"No service with slug '{slug}'", err=True)
        sys.exit(1)
    click.echo(json.dumps(s, indent=2))


@service.command("enable")
@click.argument("slug")
def service_enable(slug):
    """Enable a service (it'll be included in `find-daily` runs)."""
    if service_mod.set_enabled(slug, True):
        click.echo(f"Enabled {slug}")
    else:
        click.echo(f"No service with slug '{slug}'", err=True)
        sys.exit(1)


@service.command("disable")
@click.argument("slug")
def service_disable(slug):
    """Disable a service (skipped in `find-daily`)."""
    if service_mod.set_enabled(slug, False):
        click.echo(f"Disabled {slug}")
    else:
        click.echo(f"No service with slug '{slug}'", err=True)
        sys.exit(1)


@cli.command("add-csv")
@click.argument("path", type=click.Path(exists=True, dir_okay=False))
def add_csv(path: str):
    """Import leads from a CSV. Required header: email. Optional: company,domain,first_name,last_name,role."""
    cfg = _cfg()
    db = _db(cfg)
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        n = 0
        for row in reader:
            email = (row.get("email") or "").strip()
            if "@" not in email:
                continue
            db.upsert_lead(
                email=email,
                company=row.get("company"),
                domain=row.get("domain") or email.split("@", 1)[1],
                first_name=row.get("first_name"),
                last_name=row.get("last_name"),
                role=row.get("role"),
                source="csv",
            )
            n += 1
    click.echo(f"Imported {n} leads from {path}.")


# ---------------------------------------------------------------------------
# Sending commands (import lazily so non-Gmail commands work without OAuth set up)
# ---------------------------------------------------------------------------
@cli.command()
@click.option("--dry-run", is_flag=True, help="Generate emails but don't send")
def send(dry_run: bool):
    """Send initial emails to all 'new' leads (up to daily cap)."""
    cfg = _cfg()
    db = _db(cfg)
    from src.scheduler import send_initial_batch
    from src.gmail_client import GmailClient
    gmail = None if dry_run else GmailClient()
    result = send_initial_batch(db, gmail, cfg, dry_run=dry_run)
    click.echo(json.dumps(result, indent=2))


@cli.command("check-replies")
def check_replies():
    """Fetch replies for all contacted leads and classify them."""
    cfg = _cfg()
    db = _db(cfg)
    from src.scheduler import process_replies
    from src.gmail_client import GmailClient
    result = process_replies(db, GmailClient())
    click.echo(json.dumps(result, indent=2))


@cli.command()
@click.option("--dry-run", is_flag=True)
def followup(dry_run: bool):
    """Send follow-up emails to contacted leads whose next_action_at is due."""
    cfg = _cfg()
    db = _db(cfg)
    from src.scheduler import send_followups
    from src.gmail_client import GmailClient
    gmail = None if dry_run else GmailClient()
    result = send_followups(db, gmail, cfg, dry_run=dry_run)
    click.echo(json.dumps(result, indent=2))


@cli.command()
@click.option("--dry-run", is_flag=True)
def run(dry_run: bool):
    """Full cycle: process replies, send initials, send follow-ups."""
    cfg = _cfg()
    db = _db(cfg)
    from src.scheduler import process_replies, send_initial_batch, send_followups
    from src.gmail_client import GmailClient
    gmail = None if dry_run else GmailClient()

    if not dry_run:
        click.echo("=> check-replies")
        click.echo(json.dumps(process_replies(db, gmail), indent=2))

    click.echo("=> send initials")
    click.echo(json.dumps(send_initial_batch(db, gmail, cfg, dry_run=dry_run), indent=2))

    click.echo("=> send follow-ups")
    click.echo(json.dumps(send_followups(db, gmail, cfg, dry_run=dry_run), indent=2))


# ---------------------------------------------------------------------------
# Inspection commands
# ---------------------------------------------------------------------------
@cli.command()
def status():
    """Counts by status."""
    cfg = _cfg()
    db = _db(cfg)
    click.echo(json.dumps(db.stats(), indent=2))
    click.echo(f"sent today: {db.sent_today_count()}")


@cli.command("list")
@click.option("--status", "status_filter", default="new")
def list_cmd(status_filter: str):
    """List leads in a given status."""
    cfg = _cfg()
    db = _db(cfg)
    rows = db.leads_by_status(status_filter)
    for r in rows:
        click.echo(f"{r['id']:>4}  {r['email']:40s}  {r['company'] or '-':30s}  "
                   f"fu={r['followup_count']}  next={r['next_action_at'] or '-'}")
    click.echo(f"\n{len(rows)} leads with status={status_filter}")


# ---------------------------------------------------------------------------
# Portfolio management
# ---------------------------------------------------------------------------
@cli.group()
def portfolio():
    """Manage portfolio projects referenced in your cold emails."""


@portfolio.command("list")
def portfolio_list():
    """Show all portfolio entries."""
    items = portfolio_mod.load()
    if not items:
        click.echo("No portfolios yet. Add one with: python main.py portfolio add")
        return
    for p in items:
        tags = ", ".join(p.get("tags") or []) or "-"
        click.echo(f"[{p['slug']}] {p['title']}")
        click.echo(f"    url:    {p['url']}")
        click.echo(f"    tags:   {tags}")
        if p.get("client_type"):
            click.echo(f"    client: {p['client_type']}")
        if p.get("outcome"):
            click.echo(f"    result: {p['outcome']}")
        click.echo(f"    desc:   {p['description']}")
        click.echo("")
    click.echo(f"{len(items)} portfolio(s).")


@portfolio.command("add")
@click.option("--title", prompt="Title", help="Short project name")
@click.option("--description", prompt="Description", help="What the project shows / problem solved")
@click.option("--url", prompt="URL", help="Public link the AI will paste in the email")
@click.option("--tags", prompt="Tags (comma-separated, optional)", default="",
              help="Comma-separated keywords, e.g. saas,dashboard")
@click.option("--client-type", prompt="Client type (optional)", default="",
              help="e.g. 'Series A SaaS founder'")
@click.option("--outcome", prompt="Outcome / metric (optional)", default="",
              help="Concrete result, e.g. 'cut close from 5d to 1d'")
@click.option("--slug", default="", help="Override the auto-generated slug")
def portfolio_add(title, description, url, tags, client_type, outcome, slug):
    """Add a new portfolio entry. Prompts for fields if not passed as flags."""
    entry = portfolio_mod.add(
        title=title,
        description=description,
        url=url,
        tags=[t.strip() for t in tags.split(",") if t.strip()] or None,
        client_type=client_type or None,
        outcome=outcome or None,
        slug=slug or None,
    )
    click.echo(f"Added [{entry['slug']}] {entry['title']}")


@portfolio.command("remove")
@click.argument("slug")
def portfolio_remove(slug):
    """Remove a portfolio entry by slug."""
    if portfolio_mod.remove(slug):
        click.echo(f"Removed {slug}")
    else:
        click.echo(f"No portfolio with slug '{slug}'", err=True)
        sys.exit(1)


@portfolio.command("show")
@click.argument("slug")
def portfolio_show(slug):
    """Print one portfolio entry as JSON."""
    p = portfolio_mod.find(slug)
    if not p:
        click.echo(f"No portfolio with slug '{slug}'", err=True)
        sys.exit(1)
    click.echo(json.dumps(p, indent=2))


if __name__ == "__main__":
    cli()
