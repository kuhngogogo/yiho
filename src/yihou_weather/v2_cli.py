"""Command line for the weather Runtime with optional Cloud delivery."""

import argparse
from datetime import datetime
import json
from pathlib import Path
import signal
from tempfile import TemporaryDirectory
from threading import Event

from .cloud_delivery import CloudDelivery
from .config import ConfigError, load_config
from .demo import synthetic_weather
from .models import V2WeatherBundle, WeatherDataError
from .qweather import RequestPolicy, fetch_weather
from .state import AlreadyRunning, StateError
from .v2_service import REQUEST_BUDGET, STATE_DIR, Runtime, SlotRequestBudget, read_state, slot, utc_now


def _fixture(path, *, refresh_synthetic=False):
    snapshot = V2WeatherBundle.from_json(
        path.read_text(encoding="utf-8") if path else synthetic_weather().bundle.to_json()
    )

    def provide(now, _):
        if path is None and refresh_synthetic:
            return V2WeatherBundle.from_json(synthetic_weather(now=now).bundle.to_json())
        if snapshot.generated_at > now:
            raise WeatherDataError("Offline fixture is newer than the clock.")
        return snapshot

    return snapshot, provide


def _run(args, directory):
    stop = Event()
    handlers = {}
    if args.command == "serve":
        for sig in (signal.SIGTERM, signal.SIGINT):
            handlers[sig] = signal.signal(sig, lambda *_: stop.set())

    try:
        clock = utc_now
        delivery = None
        if args.offline:
            snapshot, provider = _fixture(args.fixture, refresh_synthetic=args.command == "serve")
            city = snapshot.city
            if args.command == "once":
                now = datetime.fromisoformat(args.at) if args.at else snapshot.generated_at
                clock = lambda: now
        else:
            settings = load_config(args.config.expanduser() if args.config else None)
            city = settings.city

            def provider(now, previous):
                refresh_id = slot(now)
                budget = SlotRequestBudget(directory, refresh_id, clock)
                policy = RequestPolicy(refresh_id, budget.reserve,
                                       lambda event: print(json.dumps(event), flush=True), stop.wait)
                return fetch_weather(settings, bundle_type=V2WeatherBundle, max_requests=REQUEST_BUDGET,
                                     previous_history=previous, clock=clock, request_policy=policy)

            if args.push:
                if settings.cloud is None or not settings.cloud.enabled:
                    raise ConfigError("Cloud upload requires an explicitly enabled target.")
                delivery = CloudDelivery(directory, settings.cloud, clock=clock)

        runtime = Runtime(directory, provider, city=city, clock=clock, log=lambda line: print(line, flush=True))
        state = runtime.run(wait=stop.wait if args.command == "serve" else None, delivery=delivery)
        return int(bool(state["weather_error"] or state["render_error"] or (args.push and state["cloud_error"])))
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m yihou_weather")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("once", "serve"):
        command = commands.add_parser(name)
        mode = command.add_mutually_exclusive_group(required=True)
        mode.add_argument("--offline", action="store_true")
        mode.add_argument("--live", action="store_true")
        command.add_argument("--push", action="store_true", help="Allow upload to one configured Cloud slot")
        command.add_argument("--config", type=Path)
        command.add_argument("--fixture", type=Path)
        command.add_argument("--at", help="ISO timestamp for an offline one-shot")
        command.add_argument("--state-dir", type=Path, help="Retain offline state under /tmp")
    status = commands.add_parser("status")
    status.add_argument("--state-dir", type=Path, help="Inspect retained offline state under /tmp")
    args = parser.parse_args(argv)

    try:
        directory = args.state_dir.resolve() if args.state_dir is not None else STATE_DIR
        if args.state_dir is not None and (directory == Path("/tmp") or not directory.is_relative_to("/tmp")):
            parser.error("Offline state must be a dedicated subdirectory of /tmp.")
        if args.command == "status":
            print(json.dumps(read_state(directory), ensure_ascii=False))
            return 0
        if args.offline:
            if args.push or args.config or (args.at and args.command != "once"):
                parser.error("Offline mode uses no credentials and cannot upload. --at requires once.")
            if args.state_dir is None:
                with TemporaryDirectory(prefix="yihou-cloud-offline-") as temporary:
                    return _run(args, Path(temporary))
        elif args.fixture or args.at or args.state_dir:
            parser.error("Fixture, clock override, and temporary state require offline mode.")
        return _run(args, directory)
    except AlreadyRunning:
        print('{"error":"already_running"}')
        return 75
    except ConfigError as error:
        print(json.dumps({"error": "configuration", "detail": str(error)}))
        return 1
    except (OSError, ValueError, StateError, WeatherDataError):
        print('{"error":"local_input_or_state"}')
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
