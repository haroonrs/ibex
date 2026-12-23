def main() -> None:
    import uvicorn

    uvicorn.run("ibex_api.modules.lead_hub.app:app", host="0.0.0.0", port=8000)
