"""Command-line interface (`qrouter`) for quota-router."""

from __future__ import annotations

import argparse
import json
import shutil
import signal
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any

from quota_router import __version__
from quota_router.config import DEFAULT_CONFIG_PATH, RouterConfig, load_config
from quota_router.credentials import mask_secret, resolve_credential
from quota_router.daemon import check_readyz, generate_launchd_plist, read_pid, start_daemon, stop_daemon
from quota_router.integrate import integrate_harness, revert_harness, run_harness
from quota_router.mcp_server import MCPServer
from quota_router.pacing import PacingRouter
from quota_router.probes import create_default_registry
from quota_router.probes.base import ProbeScheduler
from quota_router.probes.manual import calibrate_manual_pool
from quota_router.proxy import QuotaProxyServer
from quota_router.store import StateStore


def _find_example_config() -> Path | None:
    for p in (
        Path(__file__).resolve().parents[2] / "config.example.toml",
        Path.cwd() / "config.example.toml",
        Path(__file__).resolve().parent / "data" / "bundled" / "config.example.toml",
    ):
        if p.is_file():
            return p
    return None


def _cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.output or DEFAULT_CONFIG_PATH).expanduser()
    if target.exists() and not args.force:
        print(f"Config already exists at {target}. Use --force to overwrite.")
        return 1
    src = _find_example_config()
    target.parent.mkdir(parents=True, exist_ok=True)
    if src is not None:
        shutil.copy2(src, target)
    else:
        target.write_text(
            '[server]\nhost = "127.0.0.1"\nport = 41580\n',
            encoding="utf-8",
        )
    print(f"Created starter config at {target}")
    print("Next steps: edit pool credentials/models, then run `qrouter doctor` and `qrouter start`.")
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    errs = cfg.validate()
    if errs:
        for e in errs:
            print(f"[config error] {e}", file=sys.stderr)
        return 2

    store = StateStore(cfg.server.state_db, audit_log_path=cfg.server.audit_log)
    router = PacingRouter(cfg, store)
    scheduler = ProbeScheduler(cfg, store, create_default_registry())
    server = QuotaProxyServer(cfg, store, router, scheduler=scheduler)

    def _handle_sig(signum: int, frame: Any) -> None:
        server.draining = True
        scheduler.stop()
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    scheduler.start()
    print(
        f"quota-router v{__version__} listening on http://{cfg.server.host}:{cfg.server.port} "
        f"(dashboard: http://{cfg.server.host}:{cfg.server.port}/_dashboard)",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        scheduler.stop()
        server.server_close()
        store.close()
    return 0


def _cmd_start(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    errs = cfg.validate()
    if errs:
        for e in errs:
            print(f"[config error] {e}", file=sys.stderr)
        return 2
    ok, msg = start_daemon(config_path=cfg.config_path, host=cfg.server.host, port=cfg.server.port)
    print(msg)
    return 0 if ok else 1


def _cmd_stop(args: argparse.Namespace) -> int:
    ok, msg = stop_daemon()
    print(msg)
    return 0 if ok else 1


def _cmd_ui(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    host_display = "localhost" if cfg.server.host in ("127.0.0.1", "0.0.0.0", "::1") else cfg.server.host
    url = f"http://{host_display}:{cfg.server.port}/_dashboard"
    ready = check_readyz(cfg.server.host, cfg.server.port, timeout=0.8)
    if not ready and not args.no_start:
        ok, msg = start_daemon(config_path=cfg.config_path, host=cfg.server.host, port=cfg.server.port)
        print(msg)
        ready = ok
    print(f"Quota Router Console: {url}")
    if not ready:
        print("Note: proxy is not running yet. Start it with `qrouter start`.")
    if not args.no_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    return 0


def _render_status(cfg: RouterConfig, store: StateStore, refresh: bool = False, as_json: bool = False) -> int:
    scheduler = ProbeScheduler(cfg, store, create_default_registry())
    if refresh:
        scheduler.refresh_all()
    router = PacingRouter(cfg, store)
    snaps = store.get_all_snapshots()
    cooldowns = store.list_active_cooldowns()
    ready = check_readyz(cfg.server.host, cfg.server.port, timeout=0.8)
    recs = router.recommend_all_pools(task="general")

    payload: dict[str, Any] = {
        "proxy_ready": bool(ready),
        "proxy_pid": read_pid(),
        "proxy_url": f"http://{cfg.server.host}:{cfg.server.port}",
        "preference_bias": round(router.get_effective_preference_bias(), 4),
        "pools": {},
        "tiers": {},
        "cooldowns": cooldowns,
    }
    for pid, pool in cfg.pools.items():
        snap = snaps.get(pid)
        rec = recs.get(pid)
        payload["pools"][pid] = {
            "display_name": pool.display_name,
            "probe": pool.probe,
            "control_plane_only": pool.control_plane_only,
            "burn_rate_5h_pct_per_hour": round(store.get_burn_rate(pid, "five_hour"), 2),
            "snapshot": snap.to_dict() if snap else None,
            "model_recommendation": rec.to_dict() if rec else None,
        }
    for tname in cfg.tiers:
        payload["tiers"][tname] = router.route(
            f"auto:{tname}",
            protocol="chat_completions",
            include_control_plane=True,
        ).to_dict()

    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False))
        return 0

    state_txt = f"ONLINE (http://{cfg.server.host}:{cfg.server.port}/_dashboard)" if ready else "STOPPED"
    print(f"=== quota-router v{__version__} | Proxy: {state_txt} ===")
    print()
    for pid, pinfo in payload["pools"].items():
        snap = pinfo["snapshot"]
        burn = pinfo["burn_rate_5h_pct_per_hour"]
        rec = pinfo.get("model_recommendation") or {}
        rec_model = rec.get("new_session_model") or "-"
        rec_pace = rec.get("pace_state") or "unknown"
        if not snap:
            print(f"  [{pid:18s}] no snapshot yet (run `qrouter status --refresh`)")
            continue
        if not snap["ok"]:
            print(f"  [{pid:18s}] ERROR ({snap['source']}): {snap.get('error')}")
            continue
        wins = snap.get("windows") or {}
        fh = wins.get("five_hour", {}).get("used_percent")
        wk = wins.get("weekly", {}).get("used_percent")
        mo = wins.get("monthly", {}).get("used_percent")
        fh_s = f"{fh:5.1f}%" if fh is not None else "   n/a"
        wk_s = f"{wk:5.1f}%" if wk is not None else "   n/a"
        mo_s = f"{mo:5.1f}%" if mo is not None else "   n/a"
        tag = "THROTTLED" if snap.get("throttled_until") else snap["source"]
        print(
            f"  [{pid:18s}] 5h:{fh_s} | wk:{wk_s} | mo:{mo_s} | burn:{burn:5.1f}%/h  [{tag}]  rec:{rec_model} ({rec_pace})"
        )
    print()
    print("Tier Recommendations:")
    for tname, tinfo in payload["tiers"].items():
        sel = tinfo.get("selected")
        if sel:
            print(f"  auto:{tname:14s} -> {sel['pool_id']} / {sel['model']}  (score={sel['score']}, {sel['reason']})")
        else:
            print(f"  auto:{tname:14s} -> NONE (all pools exhausted or cooling down)")
    if cooldowns:
        print()
        print("Active Cooldowns:")
        for cd in cooldowns:
            print(f"  - {cd['pool_id']}/{cd['model']}: {cd['remaining_seconds']}s ({cd['reason']})")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    store = StateStore(cfg.server.state_db, audit_log_path=cfg.server.audit_log)
    try:
        return _render_status(cfg, store, refresh=args.refresh, as_json=args.json)
    finally:
        store.close()


def _cmd_recommend(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    store = StateStore(cfg.server.state_db, audit_log_path=cfg.server.audit_log)
    try:
        router = PacingRouter(cfg, store)
        if args.pool:
            if args.pool not in cfg.pools:
                print(f"Unknown pool '{args.pool}'. Configured pools: {', '.join(cfg.pools)}", file=sys.stderr)
                return 1
            rec = router.recommend_pool_models(
                args.pool,
                task=args.task,
                tier=args.tier,
                context_tokens=args.context_tokens,
                current_model=args.current_model,
                session_id=args.session,
            )
            if args.json:
                print(json.dumps(rec.to_dict(), indent=2, ensure_ascii=False, allow_nan=False))
            else:
                print(
                    f"[{rec.pool_id}] status={rec.status} | pace={rec.pace_state} | "
                    f"new_session={rec.new_session_model or 'NONE'} | wall={rec.wall_display}"
                )
                if rec.active_session:
                    a = rec.active_session
                    print(f"  active_session: action={a.action} target={a.target_model or '-'} ({a.reason})")
                for c in rec.candidates:
                    flag = "PARETO" if c.pareto_optimal else (f"dom({','.join(c.dominated_by)})" if c.dominated_by else c.reason)
                    print(
                        f"  - {c.model_id:22s} Q={c.task_quality:5.1f} cost={c.display_cost:8s} "
                        f"eff={c.effective_cost:5.2f} [{flag}]"
                    )
            return 0 if rec.status == "ok" else 1

        recs = router.recommend_all_pools(task=args.task, context_tokens=args.context_tokens)
        if args.json:
            print(
                json.dumps(
                    {"recommendations": {k: v.to_dict() for k, v in recs.items()}},
                    indent=2,
                    ensure_ascii=False,
                    allow_nan=False,
                )
            )
        else:
            for pid, rec in recs.items():
                print(
                    f"[{pid:18s}] status={rec.status:16s} pace={rec.pace_state:21s} "
                    f"new_session={rec.new_session_model or 'NONE'} (wall={rec.wall_display})"
                )
        return 0
    finally:
        store.close()


def _cmd_watch(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    store = StateStore(cfg.server.state_db, audit_log_path=cfg.server.audit_log)
    try:
        while True:
            print("\033[2J\033[H", end="")
            _render_status(cfg, store, refresh=args.refresh, as_json=False)
            time.sleep(max(1.0, float(args.interval)))
    except KeyboardInterrupt:
        return 0
    finally:
        store.close()


def _cmd_route(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    store = StateStore(cfg.server.state_db, audit_log_path=cfg.server.audit_log)
    try:
        router = PacingRouter(cfg, store)
        dec = router.route(
            args.model,
            protocol=args.protocol,
            explicit_tier=args.tier,
            session_id=args.session,
            include_control_plane=args.include_control_plane,
        )
        print(json.dumps(dec.to_dict(), indent=2, ensure_ascii=False, allow_nan=False))
        return 0 if dec.selected else 1
    finally:
        store.close()


def _cmd_calibrate(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.pool not in cfg.pools:
        print(f"Unknown pool '{args.pool}'. Configured pools: {', '.join(cfg.pools)}", file=sys.stderr)
        return 1
    store = StateStore(cfg.server.state_db, audit_log_path=cfg.server.audit_log)
    try:
        state = calibrate_manual_pool(
            store,
            args.pool,
            five_hour_pct=args.five_hour,
            weekly_pct=args.weekly,
            monthly_pct=args.monthly,
            throttled_minutes=args.throttled_minutes,
            reset=args.reset,
        )
        scheduler = ProbeScheduler(cfg, store, create_default_registry())
        snap = scheduler.refresh_pool(cfg.pools[args.pool])
        print(json.dumps({"pool": args.pool, "state": state, "snapshot": snap.to_dict()}, indent=2, ensure_ascii=False, allow_nan=False))
        return 0
    finally:
        store.close()


def _cmd_doctor(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    errs = cfg.validate()
    print(f"Config: {cfg.config_path}")
    if errs:
        for e in errs:
            print(f"  [FAIL] {e}")
    else:
        print("  [OK] Schema & security checks passed.")

    store = StateStore(cfg.server.state_db, audit_log_path=cfg.server.audit_log)
    scheduler = ProbeScheduler(cfg, store, create_default_registry())
    try:
        print("\nPools:")
        for pid, pool in cfg.pools.items():
            secret, src = resolve_credential(pool.credential)
            cred_status = "n/a (control-plane)" if pool.control_plane_only else f"{mask_secret(secret)} ({src})"
            snap = scheduler.refresh_pool(pool) if args.probe else store.get_snapshot(pid)
            probe_txt = "ok" if (snap and snap.ok) else (f"err: {snap.error}" if snap else "not probed yet")
            print(f"  - {pid:18s} | probe={pool.probe:14s} | cred={cred_status} | status={probe_txt}")
    finally:
        store.close()
    return 1 if errs else 0


def _cmd_integrate(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    result = integrate_harness(args.harness, cfg, apply=args.apply)
    print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
    if not args.apply and args.harness in ("agy", "hermes", "codex"):
        print("\nDry-run only. Re-run with `--apply` to write changes (original files will be backed up automatically).")
    return 0


def _cmd_revert(args: argparse.Namespace) -> int:
    ok, msg = revert_harness(args.harness)
    print(msg)
    return 0 if ok else 1


def _cmd_run(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    extra = list(args.extra_args)
    if extra and extra[0] == "--":
        extra = extra[1:]
    return run_harness(args.harness, extra, cfg, tier=args.tier, auto_start=not args.no_auto_start)


def _cmd_mcp(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    store = StateStore(cfg.server.state_db, audit_log_path=cfg.server.audit_log)
    try:
        MCPServer(cfg, store).serve_stdio()
    finally:
        store.close()
    return 0


def _cmd_launchd(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    plist = generate_launchd_plist(config_path=cfg.config_path)
    if args.write:
        dst = Path("~/Library/LaunchAgents/io.quota-router.proxy.plist").expanduser()
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(plist, encoding="utf-8")
        print(f"Wrote LaunchAgent plist to {dst}")
        print(f"Load with: launchctl load {dst}")
    else:
        print(plist)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qrouter",
        description="Universal quota-aware LLM router, local streaming proxy, and MCP control plane.",
    )
    parser.add_argument("--version", action="version", version=f"quota-router {__version__}")
    parser.add_argument("-c", "--config", default=None, help="Path to config.toml / config.yaml / config.json")
    # SUPPRESS keeps a subcommand-level --config from overwriting the top-level value (and vice versa).
    common_cfg = argparse.ArgumentParser(add_help=False)
    common_cfg.add_argument(
        "-c", "--config", default=argparse.SUPPRESS, help="Path to config.toml / config.yaml / config.json"
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", parents=[common_cfg], help="Create a starter config.toml")
    p_init.add_argument("-o", "--output", default=None)
    p_init.add_argument("--force", action="store_true")
    p_init.set_defaults(func=_cmd_init)

    p_serve = sub.add_parser("serve", parents=[common_cfg], help="Run the proxy server in the foreground")
    p_serve.set_defaults(func=_cmd_serve)

    p_start = sub.add_parser("start", parents=[common_cfg], help="Start the proxy daemon in the background")
    p_start.set_defaults(func=_cmd_start)

    p_stop = sub.add_parser("stop", parents=[common_cfg], help="Stop the background proxy daemon")
    p_stop.set_defaults(func=_cmd_stop)

    p_ui = sub.add_parser("ui", parents=[common_cfg], aliases=["open"], help="Open the interactive Web Console in your browser")
    p_ui.add_argument("--no-start", action="store_true", help="Do not auto-start the proxy daemon if stopped")
    p_ui.add_argument("--no-browser", action="store_true", help="Print the console URL without opening a browser")
    p_ui.set_defaults(func=_cmd_ui)

    p_status = sub.add_parser("status", parents=[common_cfg], help="Show live quota status, model recommendations, and tier picks")
    p_status.add_argument("--refresh", action="store_true", help="Run live probe adapters before displaying")
    p_status.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_status.set_defaults(func=_cmd_status)

    p_rec = sub.add_parser(
        "recommend", parents=[common_cfg], help="Inspect burn-rate-aware per-pool model recommendations & Pareto frontier"
    )
    p_rec.add_argument("--pool", default=None, help="Specific pool ID (omit for all pools)")
    p_rec.add_argument("--tier", default=None, help="Optional tier filter for per-candidate cutoffs")
    p_rec.add_argument("--task", default="general", choices=["long", "fast", "boss", "general"])
    p_rec.add_argument("--context-tokens", type=int, default=0)
    p_rec.add_argument("--current-model", default=None)
    p_rec.add_argument("--session", default=None)
    p_rec.add_argument("--json", action="store_true")
    p_rec.set_defaults(func=_cmd_recommend)

    p_watch = sub.add_parser("watch", parents=[common_cfg], help="Live terminal dashboard refreshing every N seconds")
    p_watch.add_argument("-n", "--interval", type=float, default=5.0)
    p_watch.add_argument("--refresh", action="store_true")
    p_watch.set_defaults(func=_cmd_watch)

    p_route = sub.add_parser("route", parents=[common_cfg], help="Inspect routing decision and pacing scores for a model/tier")
    p_route.add_argument("model", nargs="?", default="auto:long")
    p_route.add_argument("--tier", default=None)
    p_route.add_argument("--protocol", default="chat_completions")
    p_route.add_argument("--session", default=None)
    p_route.add_argument("--include-control-plane", action="store_true")
    p_route.set_defaults(func=_cmd_route)

    p_cal = sub.add_parser("calibrate", parents=[common_cfg], help="Calibrate a manual/closed pool or report throttling")
    p_cal.add_argument("pool", help="Pool ID to calibrate")
    p_cal.add_argument("--five-hour", type=float, default=None)
    p_cal.add_argument("--weekly", type=float, default=None)
    p_cal.add_argument("--monthly", type=float, default=None)
    p_cal.add_argument("--throttled-minutes", type=float, default=None)
    p_cal.add_argument("--reset", action="store_true")
    p_cal.set_defaults(func=_cmd_calibrate)

    p_doc = sub.add_parser("doctor", parents=[common_cfg], help="Validate config, credentials (redacted), and probe health")
    p_doc.add_argument("--probe", action="store_true", help="Actively invoke all probe adapters")
    p_doc.set_defaults(func=_cmd_doctor)

    p_int = sub.add_parser("integrate", parents=[common_cfg], help="Preview (--dry-run) or apply harness integration (agy/hermes/codex)")
    p_int.add_argument("harness", help="Target harness: agy, hermes, codex, claude, dsh")
    p_int.add_argument("--apply", action="store_true", help="Write changes (auto-backs up original files)")
    p_int.set_defaults(func=_cmd_integrate)

    p_rev = sub.add_parser("revert", parents=[common_cfg], help="Revert the latest backup for a harness integration")
    p_rev.add_argument("harness", help="Target harness: agy, hermes, codex")
    p_rev.set_defaults(func=_cmd_revert)

    p_run = sub.add_parser("run", parents=[common_cfg], help="Zero-invasion launcher: ensure proxy is ready and run harness")
    p_run.add_argument("harness", help="Harness command (codex, claude, hermes, dsh)")
    p_run.add_argument("--tier", default="long", help="Default virtual tier (default: long)")
    p_run.add_argument("--no-auto-start", action="store_true")
    p_run.add_argument("extra_args", nargs=argparse.REMAINDER)
    p_run.set_defaults(func=_cmd_run)

    p_mcp = sub.add_parser("mcp", parents=[common_cfg], help="Run the stdio JSON-RPC 2.0 MCP server")
    p_mcp.set_defaults(func=_cmd_mcp)

    p_ld = sub.add_parser("launchd", parents=[common_cfg], help="Print (or write) a macOS LaunchAgent plist")
    p_ld.add_argument("--write", action="store_true", help="Write plist to ~/Library/LaunchAgents/")
    p_ld.set_defaults(func=_cmd_launchd)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
