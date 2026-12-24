import base64
import hashlib
import io
import json
import os
import sqlite3
import uuid
from datetime import datetime

import requests
from dotenv import load_dotenv
from flask import (
    Flask,
    jsonify,
    render_template,
    request,
    send_file,
)
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "dev-secret-key-change-me")

# Midtrans Configuration
MIDTRANS_IS_PRODUCTION = os.getenv("MIDTRANS_IS_PRODUCTION", "false").lower() == "true"
MIDTRANS_SERVER_KEY = os.getenv("MIDTRANS_SERVER_KEY", "").strip()
MIDTRANS_CLIENT_KEY = os.getenv("MIDTRANS_CLIENT_KEY", "").strip()
PRICE_PER_INVOICE = int(os.getenv("PRICE_PER_INVOICE", "5000"))

SNAP_API_URL = (
    "https://app.midtrans.com/snap/v1/transactions"
    if MIDTRANS_IS_PRODUCTION
    else "https://app.sandbox.midtrans.com/snap/v1/transactions"
)
CORE_API_BASE_URL = (
    "https://api.midtrans.com"
    if MIDTRANS_IS_PRODUCTION
    else "https://api.sandbox.midtrans.com"
)
SNAP_JS_URL = (
    "https://app.midtrans.com/snap/snap.js"
    if MIDTRANS_IS_PRODUCTION
    else "https://app.sandbox.midtrans.com/snap/snap.js"
)

# Gunakan /tmp di lingkungan serverless (Vercel) agar punya izin tulis
IS_VERCEL = os.getenv("VERCEL") == "1"
DB_PATH = "/tmp/orders.db" if IS_VERCEL else os.path.join(os.path.dirname(__file__), "orders.db")


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS orders (
            order_id TEXT PRIMARY KEY,
            customer_name TEXT NOT NULL,
            customer_email TEXT NOT NULL,
            invoice_data TEXT NOT NULL,
            amount INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            payment_type TEXT,
            snap_token TEXT,
            created_at TEXT NOT NULL,
            paid_at TEXT
        )
        """
    )
    conn.commit()
    conn.close()


init_db()


def format_rupiah(value):
    try:
        num = int(round(float(value)))
    except (ValueError, TypeError):
        num = 0
    return f"Rp {num:,.0f}".replace(",", ".")


def generate_midtrans_auth_header(server_key: str) -> str:
    encoded = base64.b64encode(f"{server_key}:".encode("utf-8")).decode("utf-8")
    return f"Basic {encoded}"


def verify_midtrans_signature(order_id: str, status_code: str, gross_amount: str, signature_key: str) -> bool:
    if not MIDTRANS_SERVER_KEY:
        return False
    raw = f"{order_id}{status_code}{gross_amount}{MIDTRANS_SERVER_KEY}"
    expected = hashlib.sha512(raw.encode("utf-8")).hexdigest()
    return expected == signature_key


def sync_order_status_with_midtrans(order_id: str):
    """Cek status transaksi langsung ke API Midtrans dan update DB lokal jika sudah lunas."""
    if not MIDTRANS_SERVER_KEY:
        return
    try:
        resp = requests.get(
            f"{CORE_API_BASE_URL}/v2/{order_id}/status",
            headers={
                "Accept": "application/json",
                "Authorization": generate_midtrans_auth_header(MIDTRANS_SERVER_KEY),
            },
            timeout=10,
        )
        if resp.status_code != 200:
            return
        data = resp.json()
        transaction_status = data.get("transaction_status", "")
        fraud_status = data.get("fraud_status", "")
        payment_type = data.get("payment_type", "")

        new_status = "pending"
        if transaction_status == "capture":
            new_status = "paid" if fraud_status == "accept" else "pending"
        elif transaction_status == "settlement":
            new_status = "paid"
        elif transaction_status in ("cancel", "deny", "expire"):
            new_status = "failed"

        if new_status != "pending":
            conn = get_db()
            if new_status == "paid":
                conn.execute(
                    """
                    UPDATE orders
                    SET status = 'paid', payment_type = ?, paid_at = COALESCE(paid_at, ?)
                    WHERE order_id = ?
                    """,
                    (payment_type, datetime.utcnow().isoformat(), order_id),
                )
            else:
                conn.execute(
                    "UPDATE orders SET status = ?, payment_type = ? WHERE order_id = ?",
                    (new_status, payment_type, order_id),
                )
            conn.commit()
            conn.close()
    except Exception:
        pass


def build_invoice_pdf(order_id: str, data: dict) -> io.BytesIO:
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=18 * mm,
        leftMargin=18 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "TitleStyle",
        parent=styles["Heading1"],
        fontSize=22,
        textColor=colors.HexColor("#0F172A"),
        spaceAfter=4,
    )
    subtitle_style = ParagraphStyle(
        "SubtitleStyle",
        parent=styles["Normal"],
        fontSize=10,
        textColor=colors.HexColor("#475569"),
        spaceAfter=14,
    )
    heading_style = ParagraphStyle(
        "HeadingStyle",
        parent=styles["Heading3"],
        fontSize=10,
        textColor=colors.HexColor("#0EA5E9"),
        spaceAfter=3,
    )
    normal_style = ParagraphStyle(
        "NormalStyle",
        parent=styles["Normal"],
        fontSize=10,
        textColor=colors.HexColor("#1E293B"),
        leading=14,
    )

    story = []
    story.append(Paragraph("INVOICE RESMI", title_style))
    story.append(
        Paragraph(
            f"No. Invoice: <b>{data.get('invoice_number') or order_id}</b> &nbsp;|&nbsp; "
            f"Tanggal: <b>{data.get('invoice_date') or datetime.now().strftime('%Y-%m-%d')}</b>",
            subtitle_style,
        )
    )

    # Sender & Client info side by side
    info_table = Table(
        [
            [
                Paragraph("DARI (PENGIRIM)", heading_style),
                Paragraph("KEPADA (KLIEN)", heading_style),
            ],
            [
                Paragraph(
                    f"<b>{data.get('sender_name', '-')}</b><br/>"
                    f"{data.get('sender_email', '-')}<br/>"
                    f"{data.get('sender_phone', '-')}",
                    normal_style,
                ),
                Paragraph(
                    f"<b>{data.get('client_name', '-')}</b><br/>"
                    f"{data.get('client_email', '-')}<br/>"
                    f"{data.get('client_address', '-')}",
                    normal_style,
                ),
            ],
        ],
        colWidths=[85 * mm, 85 * mm],
    )
    info_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BOTTOMPADDING", (0, 0), (-1, 0), 4),
                ("TOPPADDING", (0, 1), (-1, 1), 2),
                ("BOTTOMPADDING", (0, 1), (-1, 1), 12),
            ]
        )
    )
    story.append(info_table)
    story.append(Spacer(1, 8))

    # Items Table
    items = data.get("items", [])
    table_rows = [["Deskripsi Item / Jasa", "Qty", "Harga Satuan", "Subtotal"]]
    total = 0
    for item in items:
        desc = str(item.get("description", "-"))
        qty = float(item.get("qty", 1))
        price = float(item.get("price", 0))
        subtotal = qty * price
        total += subtotal
        table_rows.append(
            [
                desc,
                f"{qty:g}",
                format_rupiah(price),
                format_rupiah(subtotal),
            ]
        )

    table_rows.append(["", "", "TOTAL TAGIHAN", format_rupiah(total)])

    items_table = Table(
        table_rows,
        colWidths=[82 * mm, 18 * mm, 35 * mm, 35 * mm],
    )
    items_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0F172A")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, 0), 10),
                ("BOTTOMPADDING", (0, 0), (-1, 0), 8),
                ("TOPPADDING", (0, 0), (-1, 0), 8),
                ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
                ("ALIGN", (0, 0), (0, -1), "LEFT"),
                ("GRID", (0, 0), (-1, -2), 0.5, colors.HexColor("#CBD5E1")),
                ("FONTNAME", (2, -1), (-1, -1), "Helvetica-Bold"),
                ("FONTSIZE", (2, -1), (-1, -1), 11),
                ("BACKGROUND", (2, -1), (-1, -1), colors.HexColor("#F1F5F9")),
                ("TOPPADDING", (0, 1), (-1, -1), 7),
                ("BOTTOMPADDING", (0, 1), (-1, -1), 7),
            ]
        )
    )
    story.append(items_table)
    story.append(Spacer(1, 14))

    notes = data.get("notes", "").strip()
    if notes:
        story.append(Paragraph("CATATAN PEMBAYARAN", heading_style))
        story.append(Paragraph(notes.replace("\n", "<br/>"), normal_style))
        story.append(Spacer(1, 12))

    footer_style = ParagraphStyle(
        "FooterStyle",
        parent=styles["Normal"],
        fontSize=8,
        textColor=colors.HexColor("#64748B"),
    )
    story.append(
        Paragraph(
            f"Dokumen ini dibuat secara otomatis oleh KilatInvoice (Order ID: {order_id}).",
            footer_style,
        )
    )

    doc.build(story)
    buffer.seek(0)
    return buffer


@app.route("/")
def index():
    return render_template(
        "index.html",
        client_key=MIDTRANS_CLIENT_KEY,
        snap_js_url=SNAP_JS_URL,
        is_production=MIDTRANS_IS_PRODUCTION,
        price=PRICE_PER_INVOICE,
        price_formatted=format_rupiah(PRICE_PER_INVOICE),
        today=datetime.now().strftime("%Y-%m-%d"),
    )


@app.route("/api/create-transaction", methods=["POST"])
def create_transaction():
    payload = request.get_json(silent=True) or {}

    sender_name = str(payload.get("sender_name", "")).strip()
    sender_email = str(payload.get("sender_email", "")).strip()
    client_name = str(payload.get("client_name", "")).strip()
    items = payload.get("items", [])

    if not sender_name or not sender_email or not client_name:
        return jsonify({"error": "Nama pengirim, email pengirim, dan nama klien wajib diisi."}), 400
    if not isinstance(items, list) or len(items) == 0:
        return jsonify({"error": "Minimal harus ada 1 item/jasa di invoice."}), 400
    if not MIDTRANS_SERVER_KEY or not MIDTRANS_CLIENT_KEY:
        return jsonify(
            {
                "error": "MIDTRANS_SERVER_KEY / MIDTRANS_CLIENT_KEY belum dikonfigurasi di file .env."
            }
        ), 500

    order_id = f"INV-{datetime.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
    amount = PRICE_PER_INVOICE

    # Simpan pesanan di database
    conn = get_db()
    conn.execute(
        """
        INSERT INTO orders (order_id, customer_name, customer_email, invoice_data, amount, status, created_at)
        VALUES (?, ?, ?, ?, ?, 'pending', ?)
        """,
        (
            order_id,
            sender_name,
            sender_email,
            json.dumps(payload),
            amount,
            datetime.utcnow().isoformat(),
        ),
    )
    conn.commit()
    conn.close()

    # Panggil Midtrans Snap API (fokus GoPay & QRIS)
    base_url = os.getenv("APP_BASE_URL", request.host_url.rstrip("/"))
    midtrans_payload = {
        "transaction_details": {
            "order_id": order_id,
            "gross_amount": amount,
        },
        "item_details": [
            {
                "id": "INVOICE-PDF-PRO",
                "price": amount,
                "quantity": 1,
                "name": "KilatInvoice - Generate PDF Resmi",
            }
        ],
        "customer_details": {
            "first_name": sender_name[:50],
            "email": sender_email[:50],
        },
        "enabled_payments": ["gopay", "other_qris"],
        "callbacks": {
            "finish": f"{base_url}/order/{order_id}",
        },
    }

    try:
        resp = requests.post(
            SNAP_API_URL,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Authorization": generate_midtrans_auth_header(MIDTRANS_SERVER_KEY),
            },
            json=midtrans_payload,
            timeout=20,
        )
        resp_data = resp.json()
    except Exception as exc:
        return jsonify({"error": f"Gagal terhubung ke Midtrans API: {exc}"}), 502

    if resp.status_code not in (200, 201) or "token" not in resp_data:
        return jsonify(
            {
                "error": "Midtrans menolak permintaan transaksi.",
                "details": resp_data,
            }
        ), 502

    snap_token = resp_data["token"]
    conn = get_db()
    conn.execute("UPDATE orders SET snap_token = ? WHERE order_id = ?", (snap_token, order_id))
    conn.commit()
    conn.close()

    return jsonify(
        {
            "order_id": order_id,
            "snap_token": snap_token,
            "redirect_url": resp_data.get("redirect_url"),
            "amount": amount,
        }
    )


@app.route("/api/midtrans-notification", methods=["POST"])
def midtrans_notification():
    notif = request.get_json(silent=True) or {}
    order_id = notif.get("order_id", "")
    status_code = notif.get("status_code", "")
    gross_amount = notif.get("gross_amount", "")
    signature_key = notif.get("signature_key", "")
    transaction_status = notif.get("transaction_status", "")
    fraud_status = notif.get("fraud_status", "")
    payment_type = notif.get("payment_type", "")

    if not verify_midtrans_signature(order_id, status_code, gross_amount, signature_key):
        return jsonify({"error": "Invalid signature key"}), 403

    new_status = "pending"
    if transaction_status == "capture":
        new_status = "paid" if fraud_status == "accept" else "pending"
    elif transaction_status == "settlement":
        new_status = "paid"
    elif transaction_status in ("cancel", "deny", "expire"):
        new_status = "failed"

    conn = get_db()
    if new_status == "paid":
        conn.execute(
            """
            UPDATE orders
            SET status = 'paid', payment_type = ?, paid_at = ?
            WHERE order_id = ?
            """,
            (payment_type, datetime.utcnow().isoformat(), order_id),
        )
    else:
        conn.execute(
            "UPDATE orders SET status = ?, payment_type = ? WHERE order_id = ?",
            (new_status, payment_type, order_id),
        )
    conn.commit()
    conn.close()

    return jsonify({"status": "ok", "order_id": order_id, "order_status": new_status})


@app.route("/api/order-status/<order_id>")
def order_status(order_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    conn.close()

    if not row:
        return jsonify({"error": "Pesanan tidak ditemukan."}), 404

    if row["status"] != "paid":
        sync_order_status_with_midtrans(order_id)
        conn = get_db()
        row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        conn.close()

    return jsonify(
        {
            "order_id": row["order_id"],
            "status": row["status"],
            "amount": row["amount"],
            "payment_type": row["payment_type"],
            "paid_at": row["paid_at"],
            "download_url": f"/api/download/{order_id}" if row["status"] == "paid" else None,
        }
    )


@app.route("/order/<order_id>")
def order_page(order_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    conn.close()

    if not row:
        return "Pesanan tidak ditemukan.", 404

    if row["status"] != "paid":
        sync_order_status_with_midtrans(order_id)
        conn = get_db()
        row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        conn.close()

    return render_template(
        "order.html",
        order=row,
        price_formatted=format_rupiah(row["amount"]),
    )


@app.route("/api/download/<order_id>")
def download_invoice(order_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    conn.close()

    if not row:
        return jsonify({"error": "Pesanan tidak ditemukan."}), 404

    if row["status"] != "paid":
        sync_order_status_with_midtrans(order_id)
        conn = get_db()
        row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        conn.close()

    if row["status"] != "paid":
        return jsonify({"error": "Akses ditolak. Pembayaran belum lunas."}), 403

    invoice_data = json.loads(row["invoice_data"])
    pdf_buffer = build_invoice_pdf(order_id, invoice_data)
    filename = f"invoice-{order_id}.pdf"
    return send_file(
        pdf_buffer,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=filename,
    )


if __name__ == "__main__":
    app.run(debug=True, port=5000)
