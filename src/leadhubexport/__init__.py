def main() -> None:
    import uvicorn

    uvicorn.run("leadhubexport.app:app", host="0.0.0.0", port=8000)
