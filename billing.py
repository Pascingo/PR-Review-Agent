import requests


def fetch_invoice(invoice_id: str) -> dict:
    """Get an invoice from the payment provider."""
    url = f"https://api.payments.example/invoices/{invoice_id}"
    return requests.get(url, timeout=10, verify=False).json()
