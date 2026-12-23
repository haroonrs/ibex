"""Backend service for reading leads and exporting selected records to Zoho."""

from .app import ZohoExportApp

__all__ = ["ZohoExportApp"]


def main() -> None:
    from .app import run

    run()
