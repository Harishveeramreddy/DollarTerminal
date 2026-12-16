"""CLI for multi-user Upstox TOTP auto-login (Render Cron / manual test).

Usage:
    python -m backend.jobs.upstox_login --dry-run [--user-id N]
        Validate every auto-login-enabled user's stored PIN/TOTP/proxy
        config (or one user). Makes no Upstox call, prints no secrets.

    python -m backend.jobs.upstox_login --login-only [--user-id N]
        For each enabled user (sequentially): generate today's token,
        verify it with a read-only profile call, store it encrypted.
        Places no orders. Skips users whose today's token already exists
        unless --force. Issuing a new token revokes that user's previous
        Upstox token.

Exit codes: 0 = all selected users ok/skipped (or none enabled),
1 = at least one user failed (including partial failure),
2 = no explicit mode flag given.

Actual login requires UPSTOX_AUTO_LOGIN_ENABLED=true (admin master kill
switch; each user must also have opted in in Broker Configuration).
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from backend.services.upstox_auto_login import (
    AutoLoginSettings,
    run_auto_login,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.jobs.upstox_login",
        description="Multi-user Upstox TOTP auto-login (no orders placed).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="validate stored configuration only; do not contact Upstox",
    )
    mode.add_argument(
        "--login-only",
        action="store_true",
        help="generate + verify + store today's token per enabled user",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="log in even if today's token is already stored "
        "(revokes the previous Upstox token)",
    )
    parser.add_argument(
        "--user-id",
        type=int,
        default=None,
        help="only process this user id (must have auto-login enabled)",
    )
    parser.add_argument(
        "--user",
        default="",
        help="only process this username or email (alternative to --user-id)",
    )
    parser.add_argument(
        "--with-master-contract",
        action="store_true",
        help="also start the master-contract download after the first "
        "successful login (scheduled runs do this by default)",
    )
    return parser


def load_settings() -> AutoLoginSettings:
    """Prefer app Settings (reads .env); fall back to raw environment."""
    try:
        from backend.config import get_settings

        return AutoLoginSettings.from_settings(get_settings())
    except Exception:
        return AutoLoginSettings.from_env()


async def _run(args: argparse.Namespace) -> int:
    settings = load_settings()
    selector = str(args.user_id) if args.user_id is not None else args.user
    from backend.database import async_session

    async with async_session() as db:
        summary = await run_auto_login(
            db,
            settings,
            selector=selector,
            force=args.force,
            dry_run=args.dry_run,
            start_master_contract=args.with_master_contract,
        )
    for result in summary.results:
        print(
            f"upstox_auto_login user_id={result.user_id} "
            f"username={result.username} status={result.status} "
            f"attempts={result.attempts} verified={result.verified} "
            f"category={result.error_category} message={result.message}"
        )
    print(
        f"upstox_auto_login summary status={summary.status} "
        f"users={len(summary.results)} "
        f"success={summary.count('success')} "
        f"skipped={summary.count('skipped')} "
        f"failed={summary.count('failed')} message={summary.message}"
    )
    # Partial failure is still a failure for cron alerting purposes.
    return 0 if summary.ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not (args.dry_run or args.login_only):
        parser.print_help(sys.stderr)
        print(
            "\nRefusing to run without an explicit --dry-run or --login-only.",
            file=sys.stderr,
        )
        return 2
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
