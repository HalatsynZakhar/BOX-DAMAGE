"""ATTOYS admin panel and the hourly damaged-box reconciliation."""
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone
from hmac import compare_digest
import json
import sqlite3
import logging
from pathlib import Path
import subprocess
from threading import Event, Lock, Thread

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field
import uvicorn

from banner import VERSION
from mirror import (CatalogError, DEFAULTS, INVENTORY_FIELDS, ISOLATED_FIELDS, SUFFIX, Horoshop, PhotoStore,
                    SnapshotUnavailable, run_sync, sync_prices)


ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
PREFS = DATA / "box_settings.json"
JOURNAL = DATA / "last_run.json"
RESULTS = DATA / "catalog_results.json"
HOURLY = DATA / "hourly.json"
LEDGER = DATA / "photos.json"
PRICE_JOURNAL = DATA / "price_sync.json"
PRICE_INTERVAL = timedelta(minutes=10)
FULL_INTERVAL = timedelta(hours=1)
SNAPSHOT_RETRY = timedelta(minutes=5)
LOG = logging.getLogger(__name__)
LOCK = Lock()
STOP = Event()
WAKE = Event()
AUTH = HTTPBasic(auto_error=False)


def read_json(path, default=None):
    if default is not None and not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8-sig"))


def store(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def config():
    return read_json(ROOT / "config.json", read_json(ROOT / "config.example.json"))


def settings():
    return {**DEFAULTS, **read_json(PREFS, {})}


def check_sets(runtime):
    location = runtime.get("sets_registry") or ROOT.parent / "HoroshopSets" / "data" / "sets_state.json"
    path = ROOT / location
    try:
        registry = read_json(path)["sets"]
        if not isinstance(registry, dict):
            raise ValueError("Некоректний реєстр комплектів.")
        copies = {}
        for set_article, bundle in registry.items():
            members = {article.strip().upper() for article in (bundle.get("products") or [])
                       if isinstance(article, str)}
            for article in members:
                if article.endswith(SUFFIX):
                    copies.setdefault(article, []).append(set_article)
        return {"registered": len(registry), "copies": copies}
    except FileNotFoundError:
        return None
    except (KeyError, AttributeError, OSError, TypeError, ValueError):
        LOG.warning("Не вдалося перевірити реєстр комплектів.", exc_info=True)
        return None


def promotion_galleries(runtime):
    location = runtime.get("promotion_gallery_db")
    if not location:
        return {}
    file = (ROOT / location).resolve()
    if not file.is_file():
        return {}
    try:
        with closing(sqlite3.connect(f"{file.as_uri()}?mode=ro", uri=True, timeout=5)) as database:
            rows = database.execute(
                "SELECT article_key, body FROM campaigns WHERE status IN ('starting','active','ending')"
            )
            return {article.upper(): json.loads(body) for article, body in rows}
    except (OSError, sqlite3.Error, ValueError):
        LOG.warning("Не вдалося прочитати основні фото активних акцій.", exc_info=True)
        return {}


def require_admin(request: Request, login: HTTPBasicCredentials | None = Depends(AUTH)):
    password = config().get("admin_password")
    if not (login and login.username == "admin" and isinstance(password, str) and password
            and compare_digest(login.password.encode("utf-8"), password.encode("utf-8"))):
        raise HTTPException(401, "Потрібна авторизація адміністратора", headers={"WWW-Authenticate": "Basic"})
    origin = request.headers.get("origin")
    if request.method != "GET" and origin and origin != f"{request.url.scheme}://{request.url.netloc}":
        raise HTTPException(403, "Відкрийте панель на її серверній адресі")


class Preferences(BaseModel):
    percent: float = Field(ge=1, le=100)
    gift_percent: float = Field(default=DEFAULTS["gift_percent"], ge=0, le=100)
    display: bool
    absence: str = Field(min_length=1, max_length=100)
    inventory_mode: str
    enabled: bool
    exclusions: str = Field(default="", max_length=100_000)


class Job(BaseModel):
    apply: bool = False
    article: str = Field(default="", max_length=200)
    force: bool = False


class Approval(BaseModel):
    version: str


def launch(apply, article="", scheduled=False, force=False):
    if not LOCK.acquire(False):
        raise HTTPException(409, "Перевірка вже триває.")
    options = settings()
    if apply and options["approved_banner"] != VERSION:
        LOCK.release()
        raise HTTPException(409, "Поточна плашка ще не погоджена.")
    report = {"running": True, "apply": apply, "scheduled": scheduled, "article": article, "force": force,
              "started_at": datetime.now(timezone.utc).isoformat()}
    previous = read_json(JOURNAL, {})
    if "results_version" in previous:
        report["results_version"] = previous["results_version"]
    waiting_until = previous.get("waiting_until")
    retry_at = datetime.fromisoformat(waiting_until) if waiting_until else None
    if retry_at and retry_at > datetime.now(timezone.utc):
        report["waiting_until"] = waiting_until
    store(JOURNAL, report)

    def work():
        try:
            runtime = config()
            if "waiting_until" in report:
                wait = (retry_at - datetime.now(timezone.utc)).total_seconds()
                if STOP.wait(max(0, wait)):
                    return
                report.pop("waiting_until")
                store(JOURNAL, report)

            def note_rate_limit(delay):
                if delay:
                    report["waiting_until"] = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
                else:
                    report.pop("waiting_until", None)
                store(JOURNAL, report)

            shop = Horoshop(runtime, on_rate_limit=note_rate_limit)
            images = PhotoStore(runtime, shop.base)
            ledger = read_json(LEDGER, {})

            def save_progress(result, photo_state):
                store(LEDGER, photo_state)
                if "rows" in result and not report.get("results_version"):
                    version = report["started_at"] + "/preview"
                    store(RESULTS, {"version": version, "article": article, "snapshot": result["snapshot"],
                                    "preview": True, "rows": result["rows"]})
                    report["results_version"] = version
                report["result"] = {key: value for key, value in result.items() if key != "rows"}
                store(JOURNAL, report)

            with closing(shop.session):
                result = run_sync(shop, images, options, ledger, apply=apply,
                                  only=article, progress=save_progress,
                                  promotion_galleries=promotion_galleries(runtime), sets_check=check_sets(runtime))
            store(RESULTS, {"version": report["started_at"], "article": article, "preview": not apply,
                            "snapshot": result["snapshot"], "rows": result.pop("rows")})
            report.update(result=result, results_version=report["started_at"])
        except SnapshotUnavailable as error:
            report["waiting_snapshot"] = str(error)
        except Exception as error:
            LOG.exception("Не вдалося завершити перевірку BOX-DMG")
            report["error"] = str(error)
        finally:
            try:
                report.update(running=False, finished_at=datetime.now(timezone.utc).isoformat())
                store(JOURNAL, report)
                if apply and not article:
                    if "waiting_snapshot" in report:
                        retry = datetime.now(timezone.utc) + SNAPSHOT_RETRY
                        store(HOURLY, {"retry_at": retry.isoformat()})
                    else:
                        store(HOURLY, {"started_at": report["started_at"]})
            finally:
                LOCK.release()

    Thread(target=work, name="box-dmg-sync", daemon=True).start()


class PriceQuota(CatalogError):
    def __init__(self, delay):
        super().__init__("Хорошоп тимчасово обмежив запити.")
        self.delay = delay


def launch_prices(options, previous):
    if not LOCK.acquire(False):
        return

    def stop_at_limit(delay):
        raise PriceQuota(delay)

    def work():
        report = {**previous, "checked_at": datetime.now(timezone.utc).isoformat()}
        report.pop("error", None)
        report.pop("retry_at", None)
        report.pop("waiting_snapshot", None)
        try:
            shop = Horoshop(config(), on_rate_limit=stop_at_limit)
            with closing(shop.session):
                products, exported_at = shop.price_snapshot()
                if exported_at != report.get("verified_snapshot") or options["exclusions"] != report.get("exclusions"):
                    result = sync_prices(shop, products, options["exclusions"])
                    report.update(snapshot=exported_at, result=result, exclusions=options["exclusions"])
                    if not result["errors"]:
                        report["verified_snapshot"] = exported_at
        except PriceQuota as error:
            retry_at = datetime.now(timezone.utc) + timedelta(seconds=error.delay)
            report.update(error=str(error), retry_at=retry_at.isoformat())
        except SnapshotUnavailable as error:
            report["waiting_snapshot"] = str(error)
        except Exception as error:
            LOG.exception("Помилка звірки цін BOX-DMG")
            report["error"] = str(error)
        finally:
            try:
                store(PRICE_JOURNAL, report)
            finally:
                LOCK.release()

    Thread(target=work, name="box-dmg-prices", daemon=True).start()


def next_full_check(now, schedule):
    if schedule.get("retry_at"):
        return datetime.fromisoformat(schedule["retry_at"])
    last = schedule.get("started_at")
    return datetime.fromisoformat(last) + FULL_INTERVAL if last else now


def scheduler():
    while not STOP.is_set():
        try:
            options = settings()
            now = datetime.now(timezone.utc)
            schedule = read_json(HOURLY, {})
            if (options["enabled"] and options["approved_banner"] == VERSION
                    and now >= next_full_check(now, schedule)
                    and not LOCK.locked()):
                launch(True, scheduled=True)
            elif options["enabled"] and not LOCK.locked():
                prices = read_json(PRICE_JOURNAL, {})
                retry = prices.get("retry_at")
                last_check = prices.get("checked_at")
                if (not retry or now >= datetime.fromisoformat(retry)) and (
                        not last_check or now >= datetime.fromisoformat(last_check) + PRICE_INTERVAL
                ):
                    launch_prices(options, prices)
        except Exception:
            LOG.exception("Помилка планувальника")
        WAKE.wait(30)
        WAKE.clear()


def revision():
    try:
        return subprocess.check_output(
            ["git", "-c", f"safe.directory={ROOT.as_posix()}", "-C", str(ROOT), "rev-parse", "HEAD"],
            text=True, stderr=subprocess.DEVNULL, timeout=3,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


REVISION = revision()


@asynccontextmanager
async def lifecycle(_):
    STOP.clear()
    Thread(target=scheduler, daemon=True, name="box-dmg-scheduler").start()
    try:
        yield
    finally:
        STOP.set()
        WAKE.set()


app = FastAPI(title="BOX-DAMAGE · ATTOYS", lifespan=lifecycle)
ADMIN = [Depends(require_admin)]


@app.get("/health")
def health():
    return {"service": "BOX-DAMAGE", "revision": REVISION, "status": "ok"}


@app.get("/", dependencies=ADMIN)
def dashboard():
    return FileResponse(ROOT / "web.html", headers={"Cache-Control": "no-store"})


@app.get("/banner.jpg", dependencies=ADMIN)
def banner_preview():
    return FileResponse(ROOT / "banner-preview.jpg", media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/state", dependencies=ADMIN)
def state():
    report = read_json(JOURNAL, {})
    if report.get("running") and not LOCK.locked():
        report.update(running=False, error="Попередній запуск перервався. Можна повторити перевірку.")
    options = settings()
    schedule = read_json(HOURLY, {})
    if report.get("running") and report.get("apply") and not report.get("article"):
        schedule = {"started_at": report["started_at"]}
    planned = next_full_check(datetime.now(timezone.utc), schedule)
    return {"settings": options, "banner_version": VERSION, "report": report, "busy": LOCK.locked(),
            "next_full_at": planned.isoformat() if options["enabled"] and options["approved_banner"] == VERSION else None,
            "price_sync": read_json(PRICE_JOURNAL, {}), "revision": REVISION,
            "field_policy": {"isolated": ISOLATED_FIELDS, "inventory": INVENTORY_FIELDS}}


@app.get("/api/results", dependencies=ADMIN)
def results():
    return read_json(RESULTS, {"rows": []})


@app.put("/api/settings", dependencies=ADMIN)
def save_settings(req: Preferences):
    previous = settings()
    if req.inventory_mode not in {"presence", "quantity"}:
        raise HTTPException(422, "Невідомий режим обліку залишків.")
    if req.enabled and previous["approved_banner"] != VERSION:
        raise HTTPException(409, "Спочатку погодьте поточну плашку.")
    new = {**previous, **req.model_dump(exclude_unset=True), "absence": req.absence.strip()}
    if not new["absence"]:
        raise HTTPException(422, "Вкажіть статус відсутності.")
    store(PREFS, new)
    WAKE.set()
    return new


@app.post("/api/banner/approve", dependencies=ADMIN)
def approve_banner(req: Approval):
    if req.version != VERSION:
        raise HTTPException(409, "Версія плашки змінилася.")
    store(PREFS, {**settings(), "approved_banner": VERSION})
    return {"approved": VERSION}


@app.post("/api/run", status_code=202, dependencies=ADMIN)
def run(req: Job):
    launch(req.apply, req.article.strip().upper(), force=req.force)
    return Response(status_code=202)


if __name__ == "__main__":
    server = config()
    uvicorn.run(app, host=server["host"], port=server["port"])
