import os
import json
import yaml
import time
import asyncio
from typing import List, Dict, Optional, Any
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Form, BackgroundTasks
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.middleware.cors import CORSMiddleware

from app.database import (
    init_db,
    get_all_settings,
    set_setting,
    get_setting,
    get_all_discovered_models,
    get_unhealthy_models,
    get_recent_model_updates
)
from app.notifications import send_notification
from app.discovery import classify_model_tier, process_and_track_discovered_models
from app.health import probe_model, check_active_models_health
from app.capabilities import extract_capabilities, resolve_benchmarks_for_model, GEMINI_SPECS, FALLBACK_PRICING
from app.config import (
    app_state,
    get_app_setting,
    refresh_app_settings,
    APP_VERSION,
    APP_BUILD_TIME,
    DEFAULT_CONFIG_PATH,
    DEFAULT_VERTEX_CREDS,
    PROXY_URL,
    CACHE_FILE,
    CACHE_EXPIRY_DAYS,
    DEFAULT_LOCATION
)
from app.vertex import (
    get_google_access_token,
    fetch_vertex_model_metadata,
    fetch_vertex_billing_skus,
    fetch_vertex_publisher_models,
    verify_and_cache_vertex_models,
    update_vertex_creds_file,
    fetch_google_billing_info,
    fetch_vertex_spend,
    check_vertex_budget
)

from app.openrouter import (
    get_openrouter_models,
    fetch_openrouter_credits,
    check_openrouter_balance
)
from app.local_llm import verify_and_cache_local_models
from app.sync import (
    export_opencode_config,
    export_remote_opencode_config,
    test_remote_opencode_connection,
    sync_models_internal,
    verify_litellm_healthy,
    restart_litellm_internal
)
from app.mcp_server import mcp, set_app_state_ref

set_app_state_ref(app_state)
templates = Jinja2Templates(directory="app/templates")

async def initial_load_models():
    """Load OpenRouter models, local models, and check cache for Vertex on startup."""
    app_state["or_models"] = await get_openrouter_models()
    await verify_and_cache_local_models()
    try:
        if os.path.exists(CACHE_FILE):
            with open(CACHE_FILE, "r") as f:
                cache_data = json.load(f)
                if time.time() - cache_data.get("timestamp", 0) < (CACHE_EXPIRY_DAYS * 24 * 3600):
                    models = cache_data.get("models", [])
                    for m in models:
                        if "capabilities" not in m:
                            m["capabilities"] = extract_capabilities("", m["id"])
                        if "tier" not in m:
                            m["tier"] = classify_model_tier(m)
                        if "benchmarks" not in m or not m["benchmarks"]:
                            m["benchmarks"] = resolve_benchmarks_for_model(m["id"], app_state.get("or_models", []))
                    app_state["vx_models"] = models
                    app_state["last_verification_time"] = cache_data.get("timestamp", 0)
                    await process_and_track_discovered_models(app_state["or_models"] + models + app_state["local_models"], notify=False)
                    return
    except Exception as e:
        print(f"Cache load error: {e}")
        
    asyncio.create_task(verify_and_cache_vertex_models())

async def periodic_health_monitor():
    """Periodic background loop checking active model health, OpenRouter balance, and alerting outages."""
    while True:
        try:
            interval_hours = float(await get_setting("HEALTH_CHECK_INTERVAL_HOURS", "24"))
            await asyncio.sleep(max(300, interval_hours * 3600))
            print("Running periodic model health check (0 tokens / catalog mode)...")
            config_path = get_app_setting("LITELLM_CONFIG", DEFAULT_CONFIG_PATH)
            probe_mode = await get_setting("PROBE_MODE", "catalog")
            await check_active_models_health(config_path=config_path, notify=True, mode=probe_mode)
            
            # Check OpenRouter balance and low credit threshold
            try:
                print("Checking OpenRouter credit balance...")
                await check_openrouter_balance(notify=True)
            except Exception as e:
                print(f"Error checking OpenRouter balance: {e}")

            # Check Vertex AI spend and GCP billing
            try:
                print("Checking Vertex AI spend and GCP billing...")
                await check_vertex_budget(notify=True)
            except Exception as e:
                print(f"Error checking Vertex AI budget: {e}")
        except asyncio.CancelledError:

            break
        except Exception as e:
            print(f"Error in periodic health monitor: {e}")
            await asyncio.sleep(600)

from starlette.routing import Route

mcp_sse_app = mcp.http_app(transport="sse")
mcp_http_app = mcp.http_app(transport="http")

async def auto_reconcile_catalog_and_aliases() -> dict:
    """Refresh upstream catalogs, prune vanished managed models, and re-sync aliases/fallbacks if changed."""
    await initial_load_models()
    config_path = get_app_setting("LITELLM_CONFIG", DEFAULT_CONFIG_PATH)
    if not os.path.exists(config_path):
        return {"status": "skipped", "reason": "config_missing"}

    with open(config_path, "r") as f:
        cfg = yaml.safe_load(f) or {}

    all_models = (
        app_state.get("or_models", [])
        + app_state.get("vx_models", [])
        + app_state.get("local_models", [])
    )
    available_ids = {m["id"] for m in all_models if isinstance(m, dict) and m.get("id")}
    if not available_ids:
        return {"status": "skipped", "reason": "empty_catalog"}

    current_list = cfg.get("model_list") or []
    kept_ids = []
    pruned_ids = []
    for entry in current_list:
        if not isinstance(entry, dict):
            continue
        mid = (entry.get("model_info") or {}).get("id") or (entry.get("litellm_params") or {}).get("model") or ""
        if not mid:
            continue
        if mid in available_ids:
            kept_ids.append(mid)
        elif mid.startswith(("openrouter/", "vertex_ai/", "local/", "ollama_chat/", "ollama/")):
            pruned_ids.append(mid)

    from app.aliases import build_model_group_aliases, build_model_fallbacks
    old_rs = cfg.get("router_settings") or {}
    new_aliases = build_model_group_aliases(current_list, existing_aliases=old_rs.get("model_group_alias"))
    enabled_names = {m.get("model_name") for m in current_list if isinstance(m, dict) and m.get("model_name")}
    new_fallbacks = build_model_fallbacks(new_aliases, enabled_names)

    changed = bool(pruned_ids) or (new_aliases != (old_rs.get("model_group_alias") or {})) or (new_fallbacks != (old_rs.get("fallbacks") or []))
    if not changed:
        return {"status": "unchanged", "pruned": 0}

    res = await sync_models_internal(kept_ids)
    return {"status": "synced", "pruned": len(pruned_ids), "pruned_ids": pruned_ids, "sync": res}


async def periodic_auto_sync():
    """Background self-management loop: refreshes catalogs, prunes vanished models, and updates aliases."""
    while True:
        try:
            interval_hours = float(get_app_setting("AUTO_SYNC_INTERVAL_HOURS", "6"))
            if interval_hours <= 0:
                await asyncio.sleep(3600)
                continue
            await asyncio.sleep(max(300, interval_hours * 3600))
            result = await auto_reconcile_catalog_and_aliases()
            print(f"Periodic auto-sync result: {result.get('status')} (pruned={result.get('pruned', 0)})")
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"Error in periodic auto-sync: {e}")
            await asyncio.sleep(600)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    await refresh_app_settings()
    update_vertex_creds_file()
    await initial_load_models()
    
    # Start periodic health monitor and self-managing auto-sync loop
    monitor_task = asyncio.create_task(periodic_health_monitor())
    auto_sync_task = asyncio.create_task(periodic_auto_sync())
    try:
        async with mcp_sse_app.lifespan(app):
            async with mcp_http_app.lifespan(app):
                yield
    finally:
        monitor_task.cancel()
        auto_sync_task.cancel()
        for t in (monitor_task, auto_sync_task):
            try:
                await t
            except asyncio.CancelledError:
                pass

app = FastAPI(title="LiteLLM Manager", version=APP_VERSION, lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Register FastMCP routes directly for clean canonical paths (/sse, /messages, /mcp)
for route in mcp_sse_app.routes:
    app.router.routes.append(route)
    if hasattr(route, "path") and route.path == "/sse":
        app.router.routes.append(Route("/sse/", endpoint=route.endpoint, methods=route.methods))
        app.router.routes.append(Route("/sse/sse", endpoint=route.endpoint, methods=route.methods))

for route in mcp_http_app.routes:
    app.router.routes.append(route)
    if hasattr(route, "path") and route.path == "/mcp":
        app.router.routes.append(Route("/mcp/", endpoint=route.endpoint, methods=route.methods))
        app.router.routes.append(Route("/mcp/mcp", endpoint=route.endpoint, methods=route.methods))

static_dir = os.path.join(os.path.dirname(__file__), "app", "static")
if os.path.isdir(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(
        request=request, name="index.html",
        context={
            "or_models": app_state["or_models"], 
            "vx_models": app_state["vx_models"],
            "local_models": app_state.get("local_models", []),
            "version": APP_VERSION,
            "build_time": APP_BUILD_TIME
        }
    )

@app.post("/test")
async def test_model_endpoint(model_id: str = Form(...)):
    """Test model availability directly via provider APIs (1-token live probe)."""
    res = await probe_model(model_id, app_state["settings"], mode="live")
    if res["healthy"]:
        return {"status": "success", "response": res.get("response", "OK"), "latency_ms": res.get("latency_ms")}
    return {"status": "error", "message": res.get("error", "Unknown error")}

@app.post("/force-refresh")
async def force_refresh():
    if os.path.exists(CACHE_FILE):
        try:
            os.remove(CACHE_FILE)
        except Exception:
            pass
    app_state["or_models"] = await get_openrouter_models()
    await verify_and_cache_local_models()
    await verify_and_cache_vertex_models()
    return {"status": "success"}

@app.post("/restart-litellm")
async def restart_litellm_endpoint():
    return await restart_litellm_internal()

@app.get("/api/settings")
async def api_get_settings():
    return await get_all_settings()

@app.post("/api/settings")
async def api_update_settings(data: Dict[str, str]):
    for k, v in data.items():
        await set_setting(k, v)
    await refresh_app_settings()
    update_vertex_creds_file()
    return {"status": "success"}

@app.post("/api/settings/test-remote-opencode")
async def api_test_remote_opencode(data: Optional[Dict[str, Any]] = None):
    data = data or {}
    port_val = None
    if data.get("OPENCODE_REMOTE_PORT"):
        try:
            port_val = int(data.get("OPENCODE_REMOTE_PORT"))
        except (ValueError, TypeError):
            pass

    return await asyncio.to_thread(
        test_remote_opencode_connection,
        host=data.get("OPENCODE_REMOTE_HOST"),
        port=port_val,
        user=data.get("OPENCODE_REMOTE_USER"),
        key_str=data.get("OPENCODE_REMOTE_KEY"),
        passphrase=data.get("OPENCODE_REMOTE_KEY_PASSPHRASE"),
        config_path=data.get("OPENCODE_REMOTE_CONFIG_PATH")
    )

@app.get("/api/config")
async def get_config():
    try:
        with open(get_app_setting("LITELLM_CONFIG", DEFAULT_CONFIG_PATH), "r") as f:
            config = yaml.safe_load(f) or {}
            model_list = config.get("model_list", [])
            selected_ids = [
                m.get("model_info", {}).get("id") or m.get("litellm_params", {}).get("model")
                for m in model_list
                if (m.get("model_info", {}).get("id") or m.get("litellm_params", {}).get("model"))
            ]
            return {"selected_ids": selected_ids}
    except Exception as e:
        return {"error": str(e)}

@app.post("/api/sync/opencode")
async def sync_opencode():
    config_path = get_app_setting("LITELLM_CONFIG", DEFAULT_CONFIG_PATH)
    if os.path.exists(config_path):
        try:
            with open(config_path, "r") as f:
                config = yaml.safe_load(f) or {}
            models = config.get("model_list", [])
            model_group_alias = (config.get("router_settings") or {}).get("model_group_alias")
            export_opencode_config(models, model_group_alias=model_group_alias)
            remote_res = await asyncio.to_thread(export_remote_opencode_config, models, None, model_group_alias)
            return {"status": "success", "exported_models": len(models), "remote_sync": remote_res}
        except Exception as e:
            return {"status": "error", "message": str(e)}
    return {"status": "error", "message": "Config file not found"}

@app.post("/api/sync/auto")
async def sync_auto_endpoint():
    return await auto_reconcile_catalog_and_aliases()

@app.post("/sync")
async def sync_models_endpoint(request: Request):
    form_data = await request.form()
    selected_ids = form_data.getlist("models")
    return await sync_models_internal(selected_ids)

@app.get("/api/models")
async def api_models():
    return {
        "openrouter": app_state["or_models"],
        "vertex": app_state["vx_models"],
        "local": app_state.get("local_models", [])
    }

@app.get("/api/models/discovered")
async def api_discovered_models():
    models = await get_all_discovered_models()
    return [{"id": m.id, "name": m.name, "tier": m.tier, "provider": m.provider, "is_healthy": m.is_healthy, "last_error": m.last_error} for m in models]

@app.post("/api/health/check")
async def api_health_check(payload: Optional[Dict[str, str]] = None):
    mode = payload.get("mode") if payload else None
    config_path = get_app_setting("LITELLM_CONFIG", DEFAULT_CONFIG_PATH)
    return await check_active_models_health(config_path=config_path, notify=True, mode=mode)

@app.post("/api/notifications/test")
async def api_test_notification(payload: Optional[Dict[str, str]] = None):
    url = payload.get("url") if payload else None
    return await send_notification(
        title="LiteLLM Manager Test Notification",
        body="Apprise / Ntfy connectivity test is successful from LiteLLM Manager.",
        notification_type="info",
        tags="test,robot",
        override_url=url
    )

@app.get("/api/openrouter/credits")
async def api_openrouter_credits():
    """Retrieve current OpenRouter credit balance, usage, and key limits."""
    return await fetch_openrouter_credits()

@app.post("/api/openrouter/check-credits")
async def api_openrouter_check_credits(payload: Optional[Dict[str, Any]] = None):
    """Trigger an on-demand balance check with optional threshold and notification."""
    threshold = None
    notify = True
    if payload:
        if "threshold" in payload and payload["threshold"] not in (None, ""):
            try:
                threshold = float(payload["threshold"])
            except (ValueError, TypeError):
                pass
        if "notify" in payload:
            notify = bool(payload["notify"])
    return await check_openrouter_balance(notify=notify, threshold=threshold)

@app.get("/api/vertex/billing")
async def api_vertex_billing():
    """Retrieve current GCP billing status and Vertex AI spend metrics."""
    return await check_vertex_budget(notify=False)

@app.post("/api/vertex/check-budget")
async def api_vertex_check_budget(payload: Optional[Dict[str, Any]] = None):
    """Trigger an on-demand Vertex AI budget check with optional threshold and notification."""
    budget = None
    notify = True
    if payload:
        if "budget" in payload and payload["budget"] not in (None, ""):
            try:
                budget = float(payload["budget"])
            except (ValueError, TypeError):
                pass
        if "notify" in payload:
            notify = bool(payload["notify"])
    return await check_vertex_budget(notify=notify, budget=budget)

@app.get("/api/models/updates")
async def api_models_updates(limit: int = 50):
    """Retrieve recently discovered models and models with recorded price changes."""
    return await get_recent_model_updates(limit=limit)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)

