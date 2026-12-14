import os
import json
import html
import gzip
import time as _time
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET
from urllib.parse import urlparse, quote
from datetime import timezone, timedelta
import razorpay
from fastapi import FastAPI, HTTPException, Request, Header
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from dotenv import load_dotenv
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from db import engine, init_db

load_dotenv()

key_id = os.getenv("RAZORPAY_KEY_ID", "")
key_secret = os.getenv("RAZORPAY_KEY_SECRET", "")
client = razorpay.Client(auth=(key_id, key_secret)) if (key_id and key_secret) else None

app = FastAPI(title="CodeCraft Digital Store")


def build_github_invite_login_url(owner: str, repo: str) -> str:
    """Wraps the private repo invitation URL in GitHub's login redirect so unauthenticated users see a login prompt instead of a 404."""
    clean_repo = repo.removesuffix(".git")
    invite_url = f"https://github.com/{owner}/{clean_repo}/invitations"
    return f"https://github.com/login?return_to={quote(invite_url, safe='')}"


def seed_default_store():
    with engine.begin() as conn:
        row = conn.execute(text("SELECT id FROM merchants WHERE slug = 'codecraft'")).fetchone()
        if not row:
            res = conn.execute(
                text("INSERT INTO merchants (store_name, slug, email, platform_fee_percent) VALUES (:name, :slug, :email, :fee) RETURNING id"),
                {"name": "CodeCraft Store", "slug": "codecraft", "email": "support@codecraft.in", "fee": 5.0}
            )
            merchant_id = res.fetchone()[0]
            conn.execute(
                text("INSERT INTO products (merchant_id, title, price_rupees, delivery_file_url) VALUES (:mid, :title, :price, :url)"),
                {"mid": merchant_id, "title": "FastAPI + Razorpay + Neon SaaS Boilerplate", "price": 499, "url": "https://github.com/shobhitgethub/FastAPI-Razorpay-Neon-Boilerplate"}
            )


@app.on_event("startup")
def startup():
    init_db()
    seed_default_store()


class CreateStorePayload(BaseModel):
    store_name: str
    slug: str
    email: str
    product_title: str
    price: int


class AddProductPayload(BaseModel):
    slug: str
    product_title: str
    price: int
    delivery_file_url: str = "https://github.com"
    admin_key: str = ""


class UpdateProductPayload(BaseModel):
    product_id: int
    title: str
    price: int
    delivery_file_url: str
    admin_key: str = ""


class DeleteProductPayload(BaseModel):
    product_id: int
    admin_key: str = ""


class VerifyPaymentPayload(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str
    product_id: int
    buyer_email: str = ""
    github_username: str = ""


def grant_github_repo_access(repo_url: str, github_username: str) -> tuple[bool, str, str]:
    """Invites a buyer's GitHub username as a collaborator on a private GitHub repo. Returns (invited, url, diagnostic_error)."""
    pat = os.getenv("GITHUB_PAT", "").strip()
    clean_user = github_username.strip().lstrip("@")
    clean_url = (repo_url or "").strip() or "https://github.com"

    if not clean_user:
        return False, clean_url, "No GitHub username provided at checkout."
    if not pat:
        return False, clean_url, "GITHUB_PAT environment variable is missing on the server."

    parsed = urlparse(clean_url)
    if parsed.netloc.lower() != "github.com":
        return False, clean_url, f"Delivery URL '{clean_url}' is not a github.com repository URL."

    parts = [p for p in parsed.path.strip("/").split("/") if p]
    if len(parts) < 2:
        return False, clean_url, f"Delivery URL '{clean_url}' does not contain both <owner> and <repo>."

    owner, repo = parts[0], parts[1].removesuffix(".git")
    repo_web_url = f"https://github.com/{owner}/{repo}"
    invite_url = build_github_invite_login_url(owner, repo)
    api_url = f"https://api.github.com/repos/{owner}/{repo}/collaborators/{clean_user}"

    # User-owned private repos accept {} (default collaborator access); org repos accept {"permission": "pull"}
    candidate_bodies = [b"{}", json.dumps({"permission": "pull"}).encode("utf-8")]
    last_diag = f"Unexpected failure inviting @{clean_user} to {owner}/{repo}"

    for body_bytes in candidate_bodies:
        req = urllib.request.Request(
            api_url,
            data=body_bytes,
            headers={
                "Authorization": f"Bearer {pat}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
                "User-Agent": "FastCommerce-Delivery/1.0"
            },
            method="PUT"
        )
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                if resp.status in (201, 204):
                    return True, invite_url, ""
                last_diag = f"Unexpected GitHub status {resp.status} for @{clean_user} on {owner}/{repo}"
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore").strip()
            last_diag = f"GitHub API HTTP {e.code} for @{clean_user} on {owner}/{repo}: {err_body[:240]}"
            print(f"[GITHUB_INVITE_DIAG] {last_diag}")
            if e.code != 422:
                break
        except Exception as e:
            last_diag = f"GitHub API request failed for @{clean_user} on {owner}/{repo}: {e}"
            print(f"[GITHUB_INVITE_DIAG] {last_diag}")
            break

    return False, repo_web_url, last_diag

def send_delivery_email(
    to_email: str,
    product_title: str,
    delivery_url: str,
    payment_id: str,
    github_username: str = "",
    invite_sent: bool = False,
    invite_error: str = ""
):
    """Sends a transactional receipt and repository access link via Resend HTTP API."""
    api_key = os.getenv("RESEND_API_KEY", "").strip()
    from_email = os.getenv("FROM_EMAIL", "CodeCraft Store <onboarding@resend.dev>").strip()
    if not api_key or not to_email:
        return

    clean_user = github_username.strip().lstrip("@")
    if invite_sent and clean_user:
        gh_note = (
            f"<p style='color:#334155;'>A private GitHub repository collaborator invitation has been sent to "
            f"<strong>@{html.escape(clean_user)}</strong>. Make sure you are signed into that GitHub account, then accept the invite using the button below to clone or download the files.</p>"
        )
    elif clean_user:
        gh_note = (
            f"<p style='color:#991b1b;'>Automatic GitHub invite for <strong>@{html.escape(clean_user)}</strong> "
            f"needs attention ({html.escape(invite_error or 'invite not confirmed')}). "
            f"Please contact support@codecraft.in with your Payment ID and GitHub username.</p>"
        )
    else:
        gh_note = ""

    body = json.dumps({
        "from": from_email,
        "to": [to_email],
        "subject": f"Your GitHub Access Link: {product_title}",
        "html": (
            f"<div style='font-family:sans-serif;max-width:560px;margin:0 auto;padding:20px;'>"
            f"<h2 style='color:#0f172a;'>Thank you for your purchase!</h2>"
            f"<p style='color:#334155;'>Your payment (<strong>{html.escape(payment_id)}</strong>) for "
            f"<strong>{html.escape(product_title)}</strong> has been verified.</p>"
            f"{gh_note}"
            f"<p style='margin:24px 0;'>"
            f"<a href='{html.escape(delivery_url, quote=True)}' "
            f"style='background:#0284c7;color:#ffffff;padding:12px 20px;border-radius:6px;text-decoration:none;font-weight:bold;'>"
            f"Open GitHub Link</a></p>"
            f"<p style='font-size:12px;color:#64748b;'>If the button does not work, copy this link into your browser:<br>"
            f"{html.escape(delivery_url)}</p>"
            f"</div>"
        )
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "FastCommerce/1.0"
        },
        method="POST"
    )
    try:
        urllib.request.urlopen(req, timeout=10)
    except Exception as e:
        print(f"Email delivery warning: {e}")


def fetch_buyer_details(razorpay_payment_id: str, fallback_email: str = "", fallback_gh: str = "") -> tuple[str, str]:
    email = fallback_email.strip()
    gh_user = fallback_gh.strip().lstrip("@")
    if (email and gh_user) or not client or not razorpay_payment_id:
        return email, gh_user
    try:
        payment_info = client.payment.fetch(razorpay_payment_id)
        if not email:
            email = (payment_info.get("email") or "").strip()
        notes = payment_info.get("notes") or {}
        if not gh_user:
            gh_user = (notes.get("github_username") or "").strip().lstrip("@")
    except Exception as e:
        print(f"Could not fetch buyer details from Razorpay: {e}")
    return email, gh_user


def record_paid_order(
    razorpay_order_id: str,
    razorpay_payment_id: str,
    product_id: int,
    buyer_email: str = "",
    github_username: str = ""
) -> tuple[str, bool, str]:
    """Idempotently records a paid order, grants GitHub access, sends receipt email once, and returns (url, invite_sent, invite_error)."""
    should_fulfill = False
    product_title = ""
    raw_delivery_url = "https://github.com"

    with engine.begin() as conn:
        row = conn.execute(text("""
            SELECT p.title, p.price_rupees, COALESCE(p.delivery_file_url, 'https://github.com'), m.platform_fee_percent
            FROM products p
            JOIN merchants m ON p.merchant_id = m.id
            WHERE p.id = :pid
        """), {"pid": product_id}).fetchone()

        if not row:
            raise HTTPException(status_code=404, detail="Product not found")

        product_title, price, raw_delivery_url, fee_percent = row

        existing = conn.execute(
            text("SELECT id FROM orders WHERE order_id = :oid"),
            {"oid": razorpay_order_id}
        ).fetchone()

        if not existing:
            platform_cut = round(price * (fee_percent / 100.0), 2)
            merchant_share = round(price - platform_cut, 2)

            conn.execute(text("""
                INSERT INTO orders (order_id, payment_id, product_id, amount_paid_rupees, platform_fee_rupees, merchant_share_rupees, status)
                VALUES (:oid, :pid, :prod_id, :paid, :fee, :share, 'paid')
            """), {
                "oid": razorpay_order_id,
                "pid": razorpay_payment_id,
                "prod_id": product_id,
                "paid": price,
                "fee": platform_cut,
                "share": merchant_share
            })
            should_fulfill = True

    recipient, gh_user = fetch_buyer_details(razorpay_payment_id, buyer_email, github_username)
    invite_sent = False
    invite_error = ""
    final_url = raw_delivery_url

    if "github.com/" in raw_delivery_url.lower():
        invite_sent, final_url, invite_error = grant_github_repo_access(raw_delivery_url, gh_user)
    else:
        invite_error = f"Non-GitHub delivery URL configured: {raw_delivery_url}"

    if should_fulfill and recipient:
        send_delivery_email(
            recipient,
            product_title,
            final_url,
            razorpay_payment_id,
            gh_user,
            invite_sent=invite_sent,
            invite_error=invite_error
        )

    return final_url, invite_sent, invite_error


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
def home():
    with engine.connect() as conn:
        products = conn.execute(text("""
            SELECT p.title, p.price_rupees
            FROM products p
            JOIN merchants m ON p.merchant_id = m.id
            WHERE m.slug = 'codecraft'
            ORDER BY p.id ASC
        """)).fetchall()

    featured_html = "".join([
        f"<p><strong>{html.escape(p[0])}</strong> — <strong>₹{p[1]}</strong></p>"
        for p in products
    ]) or "<p>New digital products are coming soon.</p>"

    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>CodeCraft Digital Store</title>
        <style>
            body {{ font-family: system-ui, sans-serif; background: #f8fafc; color: #0f172a; margin: 0; padding: 24px; }}
            .container {{ max-width: 640px; margin: 0 auto; background: #fff; padding: 28px; border-radius: 12px; box-shadow: 0 2px 10px rgba(0,0,0,0.06); }}
            h1 {{ margin-top: 0; font-size: 24px; }}
            .btn {{ display: inline-block; background: #0284c7; color: #fff; text-decoration: none; padding: 12px 20px; border-radius: 8px; font-weight: 600; margin: 12px 0; }}
            .policies {{ margin-top: 28px; padding-top: 16px; border-top: 1px solid #e2e8f0; font-size: 12px; color: #475569; line-height: 1.6; }}
        </style>
    </head>
    <body>
        <div class="container">
            <h1>CodeCraft Digital Store</h1>
            <p>Instant private GitHub repository access for production software boilerplates, data engineering starter kits, and certification study vaults.</p>
            {featured_html}
            <a href="/store/codecraft" class="btn">View Storefront & Buy Now</a>
            <div class="policies">
                <strong>Contact Us:</strong> support@codecraft.in<br>
                <strong>Terms & Conditions:</strong> All digital products are licensed for single-user personal and commercial use upon full payment. Private GitHub repository access is granted immediately upon payment confirmation.<br>
                <strong>Privacy Policy:</strong> Customer email, GitHub username, and payment identifiers are collected strictly for order fulfillment and repository access provisioning.<br>
                <strong>Refund & Cancellation Policy:</strong> Due to the instant, irrevocable nature of private source-code access, all sales are final and non-refundable once repository access is granted.
            </div>
        </div>
    </body>
    </html>
    """


@app.get("/merchant", response_class=HTMLResponse)
@app.get("/dashboard", response_class=HTMLResponse)
@app.get("/dashboard.html", response_class=HTMLResponse)
def merchant_dashboard():
    with engine.connect() as conn:
        existing_products = conn.execute(text("""
            SELECT p.id, m.slug, p.title, p.price_rupees, COALESCE(p.delivery_file_url, 'https://github.com')
            FROM products p
            JOIN merchants m ON p.merchant_id = m.id
            ORDER BY m.slug ASC, p.id ASC
        """)).fetchall()

    product_rows = []
    for pid, m_slug, title, price, url in existing_products:
        safe_slug = html.escape(m_slug)
        safe_title = html.escape(title, quote=True)
        safe_url = html.escape(url, quote=True)
        product_rows.append(
            f'<div class="prod-item" id="prod-row-{pid}">'
            f'<div class="prod-meta">Store: <strong>{safe_slug}</strong> · ID #{pid}</div>'
            f'<div class="form-group">'
            f'<label>Title</label>'
            f'<input type="text" id="edit-title-{pid}" value="{safe_title}">'
            f'</div>'
            f'<div class="form-group">'
            f'<label>Price (INR)</label>'
            f'<input type="number" id="edit-price-{pid}" min="1" value="{price}">'
            f'</div>'
            f'<div class="form-group">'
            f'<label>Private GitHub Repo URL</label>'
            f'<input type="url" id="edit-url-{pid}" value="{safe_url}">'
            f'</div>'
            f'<div class="btn-row">'
            f'<button type="button" onclick="updateProduct({pid})">Save Changes</button>'
            f'<button type="button" class="btn-red" onclick="deleteProduct({pid})">Delete</button>'
            f'</div>'
            f'</div>'
        )

    existing_products_html = "\n".join(product_rows) or '<p style="margin:0;">No products found yet.</p>'

    dashboard_html = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>CodeCraft Merchant Dashboard</title>
    <style>
        body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #f8fafc; margin: 0; padding: 24px 16px; }
        .container { max-width: 600px; margin: 0 auto 24px; background: white; padding: 28px; border-radius: 12px; box-shadow: 0 4px 16px rgba(0,0,0,0.06); }
        h1, h2 { font-size: 22px; color: #0f172a; margin-top: 0; margin-bottom: 6px; }
        p { color: #64748b; font-size: 14px; margin-top: 0; margin-bottom: 20px; }
        .form-group { margin-bottom: 14px; }
        label { display: block; font-size: 13px; font-weight: 600; color: #334155; margin-bottom: 6px; }
        input, textarea { width: 100%; padding: 10px 12px; border: 1px solid #cbd5e1; border-radius: 6px; box-sizing: border-box; font-size: 14px; }
        button { background: #0284c7; color: white; border: none; padding: 12px 20px; border-radius: 6px; font-weight: 600; font-size: 15px; cursor: pointer; width: 100%; margin-top: 8px; }
        button:hover { background: #0369a1; }
        .btn-green { background: #16a34a; }
        .btn-green:hover { background: #15803d; }
        .btn-red { background: #dc2626; }
        .btn-red:hover { background: #b91c1c; }
        .btn-row { display: flex; gap: 10px; }
        .btn-row button { margin-top: 4px; }
        .prod-item { border: 1px solid #e2e8f0; border-radius: 8px; padding: 16px; margin-bottom: 16px; background: #f8fafc; }
        .prod-meta { font-size: 12px; color: #64748b; margin-bottom: 10px; text-transform: uppercase; }
        .result-box { margin-top: 20px; padding: 14px; background: #f0fdf4; border: 1px solid #bbf7d0; border-radius: 8px; display: none; font-size: 14px; color: #166534; }
        .result-box a { color: #15803d; font-weight: 600; word-break: break-all; }
        .error-box { margin-top: 20px; padding: 14px; background: #fef2f2; border: 1px solid #fecaca; border-radius: 8px; display: none; font-size: 14px; color: #991b1b; }
    </style>
</head>
<body>
    <div class="container">
        <h1>Add Product to Store</h1>
        <p>Publish a private GitHub repository product to your live storefront.</p>

        <form id="add-product-form">
            <div class="form-group">
                <label>Store URL Slug</label>
                <input type="text" id="add_slug" value="codecraft" required>
            </div>
            <div class="form-group">
                <label>Product Title</label>
                <input type="text" id="add_title" placeholder="e.g. Microsoft Fabric DP-600 & DP-700 Vault" required>
            </div>
            <div class="form-group">
                <label>Price (INR)</label>
                <input type="number" id="add_price" min="1" placeholder="e.g. 299" required>
            </div>
            <div class="form-group">
                <label>Private GitHub Repository URL</label>
                <input type="url" id="add_url" placeholder="https://github.com/shobhitgethub/Repo-Name" required>
            </div>
            <div class="form-group">
                <label>Admin Secret Password</label>
                <input type="password" id="add_admin_key" placeholder="Enter your ADMIN_SECRET">
            </div>
            <button type="submit" class="btn-green">Publish Product</button>
        </form>

        <div id="add-result" class="result-box">
            ✅ Product added! View it live on your storefront:<br>
            <a id="add-store-link" href="#" target="_blank"></a>
        </div>
        <div id="add-error" class="error-box"></div>
    </div>

    <div class="container">
        <h2>Manage Existing Products</h2>
        <p>Edit titles, prices, or private GitHub repository URLs.</p>

        <div class="form-group">
            <label>Admin Secret Password (Required for Save / Delete)</label>
            <input type="password" id="manage_admin_key" placeholder="Enter your ADMIN_SECRET">
        </div>

        <div id="manage-result" class="result-box" style="margin-bottom: 16px;"></div>
        <div id="manage-error" class="error-box" style="margin-bottom: 16px;"></div>

        __EXISTING_PRODUCTS__
    </div>

    <script>
        function getAdminSecret() {
            return document.getElementById('manage_admin_key').value || document.getElementById('add_admin_key').value;
        }

        async function updateProduct(productId) {
            const resBox = document.getElementById('manage-result');
            const errBox = document.getElementById('manage-error');
            resBox.style.display = 'none';
            errBox.style.display = 'none';

            const payload = {
                product_id: productId,
                title: document.getElementById('edit-title-' + productId).value.trim(),
                price: parseInt(document.getElementById('edit-price-' + productId).value),
                delivery_file_url: document.getElementById('edit-url-' + productId).value.trim(),
                admin_key: getAdminSecret()
            };

            const res = await fetch('/api/update-product', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload)
            });
            const data = await res.json();

            if (res.ok && data.success) {
                resBox.innerText = "✅ Product #" + productId + " updated successfully.";
                resBox.style.display = 'block';
            } else {
                errBox.innerText = "❌ " + (data.detail || "Failed to update product.");
                errBox.style.display = 'block';
            }
        }

        async function deleteProduct(productId) {
            if (!confirm("Delete Product #" + productId + "? This cannot be undone.")) {
                return;
            }
            const resBox = document.getElementById('manage-result');
            const errBox = document.getElementById('manage-error');
            resBox.style.display = 'none';
            errBox.style.display = 'none';

            const res = await fetch('/api/delete-product', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    product_id: productId,
                    admin_key: getAdminSecret()
                })
            });
            const data = await res.json();

            if (res.ok && data.success) {
                const row = document.getElementById('prod-row-' + productId);
                if (row) row.remove();
                resBox.innerText = "✅ Product #" + productId + " deleted.";
                resBox.style.display = 'block';
            } else {
                errBox.innerText = "❌ " + (data.detail || "Failed to delete product.");
                errBox.style.display = 'block';
            }
        }

        document.getElementById('add-product-form').onsubmit = async function(e) {
            e.preventDefault();
            const resBox = document.getElementById('add-result');
            const errBox = document.getElementById('add-error');
            resBox.style.display = 'none';
            errBox.style.display = 'none';

            const payload = {
                slug: document.getElementById('add_slug').value.trim(),
                product_title: document.getElementById('add_title').value.trim(),
                price: parseInt(document.getElementById('add_price').value),
                delivery_file_url: document.getElementById('add_url').value.trim(),
                admin_key: document.getElementById('add_admin_key').value
            };

            const res = await fetch('/api/add-product', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload)
            });
            const data = await res.json();

            if (res.ok && data.store_url) {
                const link = document.getElementById('add-store-link');
                link.href = data.store_url;
                link.innerText = window.location.origin + data.store_url;
                resBox.style.display = 'block';
                document.getElementById('add_title').value = '';
                document.getElementById('add_price').value = '';
                document.getElementById('add_url').value = '';
            } else {
                errBox.innerText = "❌ " + (data.detail || "Failed to add product.");
                errBox.style.display = 'block';
            }
        };
    </script>
</body>
</html>"""
    return dashboard_html.replace("__EXISTING_PRODUCTS__", existing_products_html)


@app.post("/api/create-store")
def create_store(payload: CreateStorePayload):
    try:
        with engine.begin() as conn:
            res = conn.execute(
                text("INSERT INTO merchants (store_name, slug, email) VALUES (:name, :slug, :email) RETURNING id"),
                {"name": payload.store_name, "slug": payload.slug.lower().strip(), "email": payload.email}
            )
            merchant_id = res.fetchone()[0]

            conn.execute(
                text("INSERT INTO products (merchant_id, title, price_rupees) VALUES (:mid, :title, :price)"),
                {"mid": merchant_id, "title": payload.product_title, "price": payload.price}
            )
    except IntegrityError:
        raise HTTPException(status_code=400, detail="Store URL slug already taken.")

    return {"store_url": f"/store/{payload.slug.lower().strip()}"}


@app.post("/api/add-product")
def add_product(payload: AddProductPayload):
    expected_admin = os.getenv("ADMIN_SECRET", "").strip()
    if expected_admin and payload.admin_key.strip() != expected_admin:
        raise HTTPException(status_code=403, detail="Invalid admin key.")

    if payload.price < 1:
        raise HTTPException(status_code=400, detail="Price must be at least ₹1.")

    clean_slug = payload.slug.lower().strip()
    clean_url = payload.delivery_file_url.strip() or "https://github.com"

    with engine.begin() as conn:
        merchant = conn.execute(
            text("SELECT id, store_name FROM merchants WHERE slug = :slug"),
            {"slug": clean_slug}
        ).fetchone()

        if not merchant:
            raise HTTPException(status_code=404, detail=f"Store '{clean_slug}' not found.")

        merchant_id, store_name = merchant
        res = conn.execute(
            text("""
                INSERT INTO products (merchant_id, title, price_rupees, delivery_file_url)
                VALUES (:mid, :title, :price, :url)
                RETURNING id
            """),
            {
                "mid": merchant_id,
                "title": payload.product_title.strip(),
                "price": payload.price,
                "url": clean_url
            }
        )
        new_product_id = res.fetchone()[0]

    return {
        "success": True,
        "product_id": new_product_id,
        "store_name": store_name,
        "store_url": f"/store/{clean_slug}"
    }


@app.post("/api/update-product")
def update_product(payload: UpdateProductPayload):
    expected_admin = os.getenv("ADMIN_SECRET", "").strip()
    if expected_admin and payload.admin_key.strip() != expected_admin:
        raise HTTPException(status_code=403, detail="Invalid admin key.")

    if not payload.title.strip():
        raise HTTPException(status_code=400, detail="Product title cannot be empty.")

    if payload.price < 1:
        raise HTTPException(status_code=400, detail="Price must be at least ₹1.")

    with engine.begin() as conn:
        res = conn.execute(
            text("""
                UPDATE products
                SET title = :title, price_rupees = :price, delivery_file_url = :url
                WHERE id = :pid
                RETURNING id
            """),
            {
                "pid": payload.product_id,
                "title": payload.title.strip(),
                "price": payload.price,
                "url": payload.delivery_file_url.strip() or "https://github.com"
            }
        ).fetchone()

        if not res:
            raise HTTPException(status_code=404, detail="Product not found.")

    return {"success": True}


@app.post("/api/delete-product")
def delete_product(payload: DeleteProductPayload):
    expected_admin = os.getenv("ADMIN_SECRET", "").strip()
    if expected_admin and payload.admin_key.strip() != expected_admin:
        raise HTTPException(status_code=403, detail="Invalid admin key.")

    with engine.begin() as conn:
        has_orders = conn.execute(
            text("SELECT id FROM orders WHERE product_id = :pid LIMIT 1"),
            {"pid": payload.product_id}
        ).fetchone()
        if has_orders:
            raise HTTPException(
                status_code=400,
                detail="Cannot delete a product with existing paid orders. Edit its title/price instead."
            )

        res = conn.execute(
            text("DELETE FROM products WHERE id = :pid RETURNING id"),
            {"pid": payload.product_id}
        ).fetchone()

        if not res:
            raise HTTPException(status_code=404, detail="Product not found.")

    return {"success": True}


@app.get("/api/order-status/{order_id}")
def get_order_status(order_id: str):
    clean_oid = order_id.strip()
    if not clean_oid:
        raise HTTPException(status_code=400, detail="Order ID required")

    with engine.connect() as conn:
        row = conn.execute(text("""
            SELECT o.status, COALESCE(p.delivery_file_url, 'https://github.com')
            FROM orders o
            JOIN products p ON o.product_id = p.id
            WHERE o.order_id = :oid
        """), {"oid": clean_oid}).fetchone()

    if not row:
        return {"paid": False}

    status_val, raw_url = row
    final_url = raw_url
    parsed = urlparse(raw_url.strip())
    parts = [p for p in parsed.path.strip("/").split("/") if p]
    if parsed.netloc.lower() == "github.com" and len(parts) >= 2:
        final_url = build_github_invite_login_url(parts[0], parts[1])

    return {
        "paid": status_val == "paid",
        "download_url": final_url
    }


@app.get("/store/{slug}", response_class=HTMLResponse)
def get_store(slug: str):
    with engine.connect() as conn:
        merchant = conn.execute(
            text("SELECT id, store_name, platform_fee_percent FROM merchants WHERE slug = :slug"),
            {"slug": slug.lower()}
        ).fetchone()

        if not merchant:
            raise HTTPException(status_code=404, detail=f"Store '{slug}' not found.")

        merchant_id, store_name, fee_percent = merchant

        products = conn.execute(text("""
            SELECT id, title, price_rupees
            FROM products
            WHERE merchant_id = :mid
            ORDER BY id ASC
        """), {"mid": merchant_id}).fetchall()

    safe_store_name = html.escape(store_name)

    if not products:
        return f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta name="viewport" content="width=device-width, initial-scale=1">
            <title>{safe_store_name} | Coming Soon</title>
            <style>
                body {{ font-family: -apple-system, sans-serif; background: #f8fafc; margin: 0; padding: 40px 16px; display: flex; justify-content: center; }}
                .card {{ background: white; padding: 36px 28px; border-radius: 12px; box-shadow: 0 4px 16px rgba(0,0,0,0.08); max-width: 420px; width: 100%; text-align: center; }}
                .badge {{ display: inline-block; background: #e0f2fe; color: #0369a1; font-size: 12px; font-weight: 700; padding: 4px 10px; border-radius: 999px; text-transform: uppercase; }}
                h1 {{ color: #0f172a; font-size: 22px; margin: 14px 0 8px; }}
                p {{ color: #64748b; font-size: 14px; line-height: 1.5; margin: 0; }}
            </style>
        </head>
        <body>
            <div class="card">
                <span class="badge">Storefront Active</span>
                <h1>{safe_store_name}</h1>
                <p>New digital products are being prepared and will be available here soon.</p>
            </div>
        </body>
        </html>
        """

    cards_html = []

    for prod_id, prod_title, price in products:
        safe_title = html.escape(prod_title)
        merchant_share = int(price * (1 - (fee_percent / 100.0)))
        platform_cut = price - merchant_share
        safe_js_title = html.escape(json.dumps(prod_title), quote=True)

        cards_html.append(
            f'<div class="card" id="product-card-{prod_id}">'
            f'<span style="color:#64748b; font-size:12px; text-transform:uppercase;">Store: {safe_store_name}</span>'
            f'<h2 style="margin: 12px 0;">{safe_title}</h2>'
            f'<h1 style="color: #0f172a;">₹{price}</h1>'
            f'<input type="email" id="buyer-email-{prod_id}" placeholder="Your email for receipt & link" required style="width:100%;padding:10px;margin-bottom:8px;border:1px solid #cbd5e1;border-radius:6px;box-sizing:border-box;font-size:14px;">'
            f'<input type="text" id="buyer-gh-{prod_id}" placeholder="Your GitHub username (for private repo invite)" required style="width:100%;padding:10px;margin-bottom:10px;border:1px solid #cbd5e1;border-radius:6px;box-sizing:border-box;font-size:14px;">'
            f'<button id="buy-btn-{prod_id}" onclick="startCheckout({prod_id}, {safe_js_title})">Buy Now</button>'
            f'<p style="font-size:11px; color:#94a3b8; margin-top:16px;">Instant Private GitHub Repo Access · Platform Fee: {fee_percent}% (₹{platform_cut})</p>'
            f'<div id="delivery-{prod_id}" class="delivery-box">'
            f'<h3 id="delivery-heading-{prod_id}" style="color:#065f46; margin: 0 0 8px;">🎉 GitHub Access Granted!</h3>'
            f'<p id="delivery-msg-{prod_id}" style="font-size:13px; color:#047857; margin:0 0 12px;">Your payment was verified and a private repository invitation has been sent to your GitHub account.</p>'
            f'<pre id="delivery-diag-{prod_id}" class="diag-box"></pre>'
            f'<a id="download-link-{prod_id}" href="#" target="_blank">📥 Accept GitHub Invite & Open Repo</a>'
            f'<p id="delivery-tip-{prod_id}" style="font-size:11px; color:#065f46; margin:10px 0 0;">Tip: Ensure you are signed into the invited GitHub account when opening the link (otherwise GitHub displays a 404 page).</p>'
            f'</div>'
            f'</div>'
        )

    all_cards = "\n".join(cards_html)

    page_html = """
    <!DOCTYPE html>
    <html>
    <head>
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>__STORE_TITLE__</title>
        <script src="https://checkout.razorpay.com/v1/checkout.js"></script>
        <style>
            body { font-family: -apple-system, sans-serif; background: #f8fafc; margin: 0; padding: 24px 16px; }
            .wrapper { max-width: 820px; margin: 0 auto; }
            .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(290px, 1fr)); gap: 20px; justify-items: center; }
            .card { background: white; padding: 28px; border-radius: 12px; box-shadow: 0 4px 16px rgba(0,0,0,0.08); width: 100%; max-width: 380px; text-align: center; box-sizing: border-box; }
            button { background: #0284c7; color: white; border: none; padding: 12px; width: 100%; border-radius: 6px; font-weight: bold; font-size: 15px; cursor: pointer; }
            button:hover { background: #0369a1; }
            .delivery-box { display: none; margin-top: 20px; padding: 16px; background: #ecfdf5; border: 1px solid #a7f3d0; border-radius: 8px; }
            .delivery-box.warn { background: #fef2f2; border-color: #fecaca; }
            .delivery-box a { color: #047857; font-weight: bold; text-decoration: underline; }
            .delivery-box.warn a { color: #991b1b; }
            .diag-box { display: none; margin: 10px 0 12px; padding: 10px; background: #fff; border: 1px solid #fca5a5; border-radius: 6px; font-size: 11px; color: #7f1d1d; text-align: left; white-space: pre-wrap; word-break: break-word; }
            .policies { max-width: 680px; margin: 28px auto 0; padding-top: 16px; border-top: 1px solid #e2e8f0; font-size: 11px; color: #64748b; line-height: 1.5; text-align: left; }
        </style>
    </head>
    <body>
        <div class="wrapper">
            <div class="grid">
                __ALL_CARDS__
            </div>

            <div class="policies">
                <strong>Contact Us:</strong> support@codecraft.in<br>
                <strong>Terms & Conditions:</strong> All digital products are licensed for single-user personal and commercial use upon full payment. Private GitHub repository access is granted immediately upon payment confirmation.<br>
                <strong>Privacy Policy:</strong> Customer email, GitHub username, and payment identifiers are collected strictly for order fulfillment and repository access provisioning.<br>
                <strong>Refund & Cancellation Policy:</strong> Due to the instant, irrevocable nature of private source-code access, all sales are final and non-refundable once repository access is granted.
            </div>
        </div>
        <script>
            function showFulfilledUI(productId, downloadUrl, githubUser, inviteSent, inviteError) {
                const emailInput = document.getElementById('buyer-email-' + productId);
                const ghInput = document.getElementById('buyer-gh-' + productId);
                const buyBtn = document.getElementById('buy-btn-' + productId);
                const deliveryBox = document.getElementById('delivery-' + productId);
                const deliveryHeading = document.getElementById('delivery-heading-' + productId);
                const deliveryMsg = document.getElementById('delivery-msg-' + productId);
                const diagBox = document.getElementById('delivery-diag-' + productId);
                const dlLink = document.getElementById('download-link-' + productId);
                const tipEl = document.getElementById('delivery-tip-' + productId);

                if (emailInput) emailInput.style.display = 'none';
                if (ghInput) ghInput.style.display = 'none';
                if (buyBtn) buyBtn.style.display = 'none';
                if (dlLink && downloadUrl) dlLink.href = downloadUrl;

                if (inviteSent) {
                    if (deliveryBox) deliveryBox.classList.remove('warn');
                    if (deliveryHeading) {
                        deliveryHeading.style.color = '#065f46';
                        deliveryHeading.innerText = '🎉 GitHub Access Granted!';
                    }
                    if (deliveryMsg) {
                        deliveryMsg.style.color = '#047857';
                        deliveryMsg.innerText = "Payment verified and a private GitHub repository invitation was sent to @" + (githubUser || "your account") + ".";
                    }
                    if (diagBox) diagBox.style.display = 'none';
                    if (dlLink) dlLink.innerText = '📥 Accept GitHub Invite & Open Repo';
                    if (tipEl) tipEl.style.display = 'block';
                } else {
                    if (deliveryBox) deliveryBox.classList.add('warn');
                    if (deliveryHeading) {
                        deliveryHeading.style.color = '#991b1b';
                        deliveryHeading.innerText = '⚠️ Payment Verified — GitHub Invite Diagnostic';
                    }
                    if (deliveryMsg) {
                        deliveryMsg.style.color = '#991b1b';
                        deliveryMsg.innerText = "Payment succeeded, but GitHub did not confirm a collaborator invite for @" + (githubUser || "the entered user") + ".";
                    }
                    if (diagBox) {
                        diagBox.innerText = inviteError || "No diagnostic message returned.";
                        diagBox.style.display = 'block';
                    }
                    if (dlLink) dlLink.innerText = '🔗 Open Repository Link';
                    if (tipEl) tipEl.style.display = 'none';
                }

                if (deliveryBox) deliveryBox.style.display = 'block';
            }

            window.addEventListener('DOMContentLoaded', async function() {
                for (let i = 0; i < localStorage.length; i++) {
                    const k = localStorage.key(i);
                    if (k && k.startsWith('codecraft_fulfilled_')) {
                        const prodId = k.replace('codecraft_fulfilled_', '');
                        try {
                            const saved = JSON.parse(localStorage.getItem(k) || '{}');
                            if (saved.download_url) {
                                showFulfilledUI(
                                    prodId,
                                    saved.download_url,
                                    saved.github_user,
                                    Boolean(saved.invite_sent),
                                    saved.invite_error || ''
                                );
                            }
                        } catch (_) {}
                    }
                    if (k && k.startsWith('codecraft_pending_')) {
                        const prodId = k.replace('codecraft_pending_', '');
                        const pendingOrderId = localStorage.getItem(k);
                        if (pendingOrderId) {
                            try {
                                const stRes = await fetch('/api/order-status/' + encodeURIComponent(pendingOrderId));
                                const stData = await stRes.json();
                                if (stData.paid && stData.download_url) {
                                    localStorage.removeItem(k);
                                    localStorage.setItem('codecraft_fulfilled_' + prodId, JSON.stringify({
                                        download_url: stData.download_url,
                                        github_user: '',
                                        invite_sent: true,
                                        invite_error: ''
                                    }));
                                    showFulfilledUI(prodId, stData.download_url, '', true, '');
                                }
                            } catch (_) {}
                        }
                    }
                }
            });

            async function startCheckout(productId, productTitle) {
                const emailInput = document.getElementById('buyer-email-' + productId);
                const ghInput = document.getElementById('buyer-gh-' + productId);
                const buyBtn = document.getElementById('buy-btn-' + productId);
                const buyerEmail = emailInput ? emailInput.value.trim() : "";
                const githubUser = ghInput ? ghInput.value.trim().replace(/^@+/, '') : "";

                if (!buyerEmail || !buyerEmail.includes('@')) {
                    alert("Please enter a valid email address for your receipt.");
                    if (emailInput) emailInput.focus();
                    return;
                }
                if (!githubUser) {
                    alert("Please enter your GitHub username so we can grant private repository access.");
                    if (ghInput) ghInput.focus();
                    return;
                }

                buyBtn.disabled = true;
                buyBtn.innerText = "Creating Order...";

                try {
                    const res = await fetch('/api/order/' + productId, {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ github_username: githubUser })
                    });
                    const data = await res.json();

                    if (!res.ok) {
                        alert(data.detail || "Error generating order");
                        buyBtn.disabled = false;
                        buyBtn.innerText = "Buy Now";
                        return;
                    }

                    localStorage.setItem('codecraft_pending_' + productId, data.order_id);

                    const rzp = new Razorpay({
                        "key": data.key_id,
                        "amount": data.amount,
                        "currency": "INR",
                        "name": __STORE_NAME__,
                        "description": productTitle,
                        "order_id": data.order_id,
                        "prefill": {
                            "email": buyerEmail
                        },
                        "modal": {
                            "ondismiss": function() {
                                buyBtn.disabled = false;
                                buyBtn.innerText = "Buy Now";
                            }
                        },
                        "handler": async function(response) {
                            buyBtn.disabled = true;
                            buyBtn.innerText = "Verifying payment & granting GitHub access...";
                            try {
                                const verifyRes = await fetch('/api/verify-and-fulfill', {
                                    method: 'POST',
                                    headers: { 'Content-Type': 'application/json' },
                                    body: JSON.stringify({
                                        razorpay_order_id: response.razorpay_order_id,
                                        razorpay_payment_id: response.razorpay_payment_id,
                                        razorpay_signature: response.razorpay_signature,
                                        product_id: productId,
                                        buyer_email: buyerEmail,
                                        github_username: githubUser
                                    })
                                });
                                const result = await verifyRes.json();
                                if (verifyRes.ok && result.success) {
                                    localStorage.removeItem('codecraft_pending_' + productId);
                                    localStorage.setItem('codecraft_fulfilled_' + productId, JSON.stringify({
                                        download_url: result.download_url,
                                        github_user: githubUser,
                                        invite_sent: Boolean(result.github_invite_sent),
                                        invite_error: result.github_invite_error || ''
                                    }));
                                    showFulfilledUI(
                                        productId,
                                        result.download_url,
                                        githubUser,
                                        Boolean(result.github_invite_sent),
                                        result.github_invite_error || ''
                                    );
                                } else {
                                    alert("Verification issue: " + (result.detail || "Please contact support@codecraft.in with Payment ID: " + response.razorpay_payment_id));
                                    buyBtn.disabled = false;
                                    buyBtn.innerText = "Buy Now";
                                }
                            } catch (err) {
                                alert("Network error while verifying payment (" + err.message + "). Payment ID: " + response.razorpay_payment_id);
                                buyBtn.disabled = false;
                                buyBtn.innerText = "Buy Now";
                            }
                        }
                    });
                    rzp.open();
                } catch (err) {
                    alert("Could not start checkout: " + err.message);
                    buyBtn.disabled = false;
                    buyBtn.innerText = "Buy Now";
                }
            }
        </script>
    </body>
    </html>
    """
    return (
        page_html
        .replace("__STORE_TITLE__", safe_store_name)
        .replace("__ALL_CARDS__", all_cards)
        .replace("__STORE_NAME__", json.dumps(store_name))
    )


class OrderInitPayload(BaseModel):
    github_username: str = ""


@app.post("/api/order/{product_id}")
def create_dynamic_order(product_id: int, payload: OrderInitPayload = OrderInitPayload()):
    if not client:
        raise HTTPException(status_code=500, detail="Razorpay credentials not configured.")

    with engine.connect() as conn:
        row = conn.execute(text("""
            SELECT p.title, p.price_rupees, m.store_name, m.platform_fee_percent
            FROM products p
            JOIN merchants m ON p.merchant_id = m.id
            WHERE p.id = :pid
        """), {"pid": product_id}).fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="Product not found")

    prod_title, price, store_name, fee_percent = row
    total_paise = price * 100
    platform_cut = int(total_paise * (fee_percent / 100.0))
    merchant_share = total_paise - platform_cut

    order = client.order.create({
        "amount": total_paise,
        "currency": "INR",
        "receipt": f"rcpt_p_{product_id}",
        "notes": {
            "product_id": str(product_id),
            "github_username": payload.github_username.strip().lstrip("@"),
            "platform_fee_paise": str(platform_cut),
            "merchant_share_paise": str(merchant_share),
            "store_name": store_name
        }
    })

    return {
        "order_id": order["id"],
        "key_id": key_id,
        "amount": total_paise
    }


@app.post("/api/verify-and-fulfill")
def verify_and_fulfill(payload: VerifyPaymentPayload):
    if not client:
        raise HTTPException(status_code=500, detail="Razorpay credentials not configured.")

    verify_data = {
        'razorpay_order_id': payload.razorpay_order_id,
        'razorpay_payment_id': payload.razorpay_payment_id,
        'razorpay_signature': payload.razorpay_signature
    }
    try:
        client.utility.verify_payment_signature(verify_data)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid payment signature")

    delivery_url, invite_sent, invite_error = record_paid_order(
        razorpay_order_id=payload.razorpay_order_id,
        razorpay_payment_id=payload.razorpay_payment_id,
        product_id=payload.product_id,
        buyer_email=payload.buyer_email,
        github_username=payload.github_username
    )

    return {
        "success": True,
        "github_invite_sent": invite_sent,
        "github_invite_error": invite_error,
        "download_url": delivery_url
    }


@app.post("/api/webhook")
async def razorpay_webhook(
    request: Request,
    x_razorpay_signature: str = Header(None)
):
    webhook_secret = os.getenv("RAZORPAY_WEBHOOK_SECRET", "")
    if not webhook_secret or not client:
        raise HTTPException(status_code=500, detail="Webhook secret or Razorpay client not configured.")

    if not x_razorpay_signature:
        raise HTTPException(status_code=400, detail="Missing X-Razorpay-Signature header")

    raw_body = await request.body()
    body_str = raw_body.decode("utf-8")

    try:
        client.utility.verify_webhook_signature(body_str, x_razorpay_signature, webhook_secret)
    except razorpay.errors.SignatureVerificationError:
        raise HTTPException(status_code=400, detail="Invalid webhook signature")

    payload = json.loads(body_str)
    if payload.get("event") == "payment.captured":
        payment_entity = payload.get("payload", {}).get("payment", {}).get("entity", {})
        razorpay_order_id = payment_entity.get("order_id")
        razorpay_payment_id = payment_entity.get("id")
        buyer_email = (payment_entity.get("email") or "").strip()
        notes = payment_entity.get("notes") or {}
        product_id_raw = notes.get("product_id")
        github_username = (notes.get("github_username") or "").strip()

        if razorpay_order_id and razorpay_payment_id and product_id_raw:
            record_paid_order(
                razorpay_order_id=razorpay_order_id,
                razorpay_payment_id=razorpay_payment_id,
                product_id=int(product_id_raw),
                buyer_email=buyer_email,
                github_username=github_username
            )

    return {"status": "ok"}


@app.get("/analytics/{slug}", response_class=HTMLResponse)
def merchant_analytics(slug: str, key: str = ""):
    expected_admin = os.getenv("ADMIN_SECRET", "").strip()
    if expected_admin and key.strip() != expected_admin:
        raise HTTPException(status_code=403, detail="Unauthorized. Append ?key=YOUR_ADMIN_SECRET to view analytics.")

    with engine.connect() as conn:
        merchant = conn.execute(
            text("SELECT id, store_name FROM merchants WHERE slug = :slug"),
            {"slug": slug.lower()}
        ).fetchone()
        if not merchant:
            raise HTTPException(status_code=404, detail="Store not found")

        merchant_id, store_name = merchant

        total_orders, gross_rev, net_payout, total_fees = conn.execute(text("""
            SELECT 
                COUNT(o.id),
                COALESCE(SUM(o.amount_paid_rupees), 0),
                COALESCE(SUM(o.merchant_share_rupees), 0),
                COALESCE(SUM(o.platform_fee_rupees), 0)
            FROM orders o
            JOIN products p ON o.product_id = p.id
            WHERE p.merchant_id = :mid AND o.status = 'paid'
        """), {"mid": merchant_id}).fetchone()

        recent_orders = conn.execute(text("""
            SELECT o.order_id, o.payment_id, p.title, o.amount_paid_rupees, o.merchant_share_rupees, o.created_at
            FROM orders o
            JOIN products p ON o.product_id = p.id
            WHERE p.merchant_id = :mid AND o.status = 'paid'
            ORDER BY o.id DESC LIMIT 10
        """), {"mid": merchant_id}).fetchall()

    ist = timezone(timedelta(hours=5, minutes=30))

    def format_ist(dt):
        if not dt:
            return "—"
        if isinstance(dt, str):
            return dt
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(ist).strftime("%d %b %Y, %I:%M %p IST")

    rows_html = "".join([
        f"<tr><td>{format_ist(r[5])}</td><td>{r[0]}</td><td>{r[1]}</td><td>{r[2]}</td><td>₹{r[3]}</td><td style='color:#16a34a; font-weight:600;'>₹{r[4]}</td></tr>"
        for r in recent_orders
    ]) or "<tr><td colspan='6' style='text-align:center; color:#94a3b8;'>No orders yet</td></tr>"

    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>{store_name} Analytics</title>
        <style>
            body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #f8fafc; margin: 0; padding: 40px 20px; }}
            .container {{ max-width: 900px; margin: 0 auto; }}
            h1 {{ color: #0f172a; margin-bottom: 24px; }}
            .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 16px; margin-bottom: 32px; }}
            .stat-card {{ background: white; padding: 20px; border-radius: 10px; box-shadow: 0 2px 8px rgba(0,0,0,0.04); }}
            .stat-title {{ font-size: 13px; color: #64748b; font-weight: 600; text-transform: uppercase; }}
            .stat-value {{ font-size: 26px; font-weight: 700; color: #0f172a; margin-top: 8px; }}
            table {{ width: 100%; border-collapse: collapse; background: white; border-radius: 10px; overflow: hidden; box-shadow: 0 2px 8px rgba(0,0,0,0.04); }}
            th, td {{ padding: 14px 16px; text-align: left; font-size: 14px; }}
            th {{ background: #f1f5f9; color: #475569; font-weight: 600; }}
            tr:not(:last-child) td {{ border-bottom: 1px solid #f1f5f9; }}
        </style>
    </head>
    <body>
        <div class="container">
            <h1>{store_name} Sales Dashboard</h1>
            <div class="grid">
                <div class="stat-card">
                    <div class="stat-title">Total Orders</div>
                    <div class="stat-value">{total_orders}</div>
                </div>
                <div class="stat-card">
                    <div class="stat-title">Gross Volume</div>
                    <div class="stat-value">₹{gross_rev}</div>
                </div>
                <div class="stat-card">
                    <div class="stat-title">Net Merchant Share</div>
                    <div class="stat-value" style="color: #16a34a;">₹{net_payout}</div>
                </div>
                <div class="stat-card">
                    <div class="stat-title">Platform Fees</div>
                    <div class="stat-value" style="color: #6366f1;">₹{total_fees}</div>
                </div>
            </div>

            <h2 style="color:#1e293b; font-size: 18px; margin-bottom: 12px;">Recent Completed Orders</h2>
            <table>
                <thead>
                    <tr>
                        <th>Date & Time</th>
                        <th>Order ID</th>
                        <th>Payment ID</th>
                        <th>Product</th>
                        <th>Gross</th>
                        <th>Net Share</th>
                    </tr>
                </thead>
                <tbody>
                    {rows_html}
                </tbody>
            </table>
        </div>
    </body>
    </html>
    """


RADAR_FEEDS = [
    ("DEV.to #help", "https://dev.to/feed/tag/help"),
    ("DEV.to #discuss", "https://dev.to/feed/tag/discuss"),
]

RADAR_CATALOG = """
1. Microsoft Fabric DP-600 & DP-700 Exam Cheat-Sheet Vault (₹299) - Fabric certification prep, DirectLake, T-SQL Warehouse, PySpark V-Order, KQL.
2. FastAPI + Razorpay + Neon SaaS Boilerplate (₹499) - Selling digital products/SaaS with FastAPI, Razorpay webhooks, and automated GitHub repo delivery.
3. Production Python + SQL Server ETL Starter Kit (₹399) - SQLAlchemy/pyodbc pooling, retry decorators, SHA-256 hash-diff, and T-SQL MERGE upserts.
4. AI Automation & Python Workflow Swipe File (₹199) - T-SQL/Python LLM prompts, structured JSON classifiers, and n8n automation blueprints.
"""


def _fetch_recent_feed_posts() -> tuple[list[dict], list[str]]:
    posts = []
    feed_errors = []
    headers = {"User-Agent": "CodeCraft-BuyerRadar/1.0"}

    for source_name, feed_url in RADAR_FEEDS:
        req = urllib.request.Request(feed_url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                root = ET.fromstring(resp.read())
            for item in root.findall("./channel/item")[:3]:
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                body = (item.findtext("description") or "")[:400]
                if link:
                    posts.append({"source": source_name, "title": title, "url": link, "snippet": body})
        except Exception as exc:
            feed_errors.append(f"{source_name}: {exc}")

    for tag in ["microsoft-fabric", "fastapi", "sql-server"]:
        se_url = f"https://api.stackexchange.com/2.3/questions?order=desc&sort=creation&tagged={tag}&site=stackoverflow&pagesize=3"
        try:
            with urllib.request.urlopen(urllib.request.Request(se_url, headers=headers), timeout=10) as resp:
                raw_bytes = resp.read()
                if resp.info().get("Content-Encoding") == "gzip" or raw_bytes[:2] == b"\x1f\x8b":
                    raw_bytes = gzip.decompress(raw_bytes)
                se_data = json.loads(raw_bytes.decode("utf-8"))
            for q in se_data.get("items", []):
                title = html.unescape(q.get("title") or "").strip()
                link = (q.get("link") or "").strip()
                tags_str = ", ".join(q.get("tags") or [])
                if link and title:
                    posts.append({
                        "source": f"StackOverflow [{tag}]",
                        "title": title,
                        "url": link,
                        "snippet": f"Tags: {tags_str}"
                    })
        except Exception as exc:
            feed_errors.append(f"StackOverflow [{tag}]: {exc}")

    try:
        hn_url = "https://hn.algolia.com/api/v1/search_by_date?query=FastAPI+OR+Fabric+OR+ETL+OR+Razorpay&tags=(story,ask_hn)&hitsPerPage=4"
        with urllib.request.urlopen(urllib.request.Request(hn_url, headers=headers), timeout=10) as resp:
            hn_data = json.loads(resp.read().decode("utf-8"))
        for hit in hn_data.get("hits", []):
            obj_id = hit.get("objectID", "")
            title = (hit.get("title") or "").strip()
            body = (hit.get("story_text") or "")[:400]
            if obj_id and title:
                posts.append({
                    "source": "Hacker News",
                    "title": title,
                    "url": f"https://news.ycombinator.com/item?id={obj_id}",
                    "snippet": body
                })
    except Exception as exc:
        feed_errors.append(f"Hacker News: {exc}")

    return posts, feed_errors


def _call_groq_batch(prompt: str) -> tuple[list[dict], str]:
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    if not groq_key:
        return [], ""
    payload = json.dumps({
        "model": "llama-3.1-8b-instant",
        "response_format": {"type": "json_object"},
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/chat/completions",
        data=payload,
        headers={"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"},
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            parsed = json.loads(data["choices"][0]["message"]["content"])
            return parsed.get("results", []), ""
    except Exception as exc:
        return [], f"Groq fallback failed: {exc}"


def _batch_score_posts_with_llm(posts: list[dict], store_url: str) -> tuple[dict[int, dict], str]:
    api_key = os.getenv("LLM_API_KEY", "").strip()
    if not posts:
        return {}, ""

    numbered_posts = "\n".join([
        f"[{i}] ({p['source']}) Title: {p['title']} | Snippet: {p['snippet']}"
        for i, p in enumerate(posts)
    ])

    prompt = (
        f"You are a strict B2B/developer lead qualifier for these digital products:\n{RADAR_CATALOG}\n\n"
        f"Evaluate each post below. Score 0-3 for narrow syntax trivia (like FastAPI Header defaults), driver bugs, or unrelated topics. "
        f"Only score 7-10 if the author is actively preparing for DP-600/DP-700, building a SaaS/payment workflow, designing SQL Server ETL pipelines, or automating Python/LLM workflows.\n\n"
        f"Posts:\n{numbered_posts}\n\n"
        f"Return a JSON object with a single key 'results', containing a list of objects for posts scoring >= 7. "
        f"Each object MUST have non-empty values for: 'index' (int), 'score' (int 7-10), 'matched_product' (string), 'reason' (1 short sentence), "
        f"and 'draft_reply' (a direct, self-contained 3-4 sentence technical answer solving their exact problem first in a neutral peer tone suitable for Stack Overflow or DEV.to—no sales hype—ending with a brief, optional reference to the matching starter kit/vault at {store_url})."
    )

    configured_model = os.getenv("LLM_MODEL", "gemini-3.8-flash").strip()
    candidates = []
    for m in [configured_model, "gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-4-hydrogen"]:
        if m and m not in candidates:
            candidates.append(m)

    last_err = "LLM_API_KEY is not set."
    if api_key:
        for model in candidates:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            gen_config: dict = {"responseMimeType": "application/json"}
            if "3.8" in model or "4-" in model:
                gen_config["thinkingConfig"] = {"thinkingLevel": "LOW"}

            payload = json.dumps({
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": gen_config
            }).encode("utf-8")

            for attempt in range(2):
                req = urllib.request.Request(
                    url,
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST"
                )
                try:
                    with urllib.request.urlopen(req, timeout=25) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                        raw_text = data["candidates"][0]["content"]["parts"][0]["text"]
                        parsed = json.loads(raw_text)
                        scored_map = {}
                        for item in parsed.get("results", []):
                            idx = int(item.get("index", -1))
                            reply_text = str(item.get("draft_reply") or "").strip()
                            if 0 <= idx < len(posts) and reply_text:
                                scored_map[idx] = item
                        note = f"Scored via fallback model ({model})." if model != candidates[0] else ""
                        return scored_map, note
                except urllib.error.HTTPError as exc:
                    err_detail = exc.read().decode("utf-8", errors="ignore")[:160]
                    last_err = f"HTTP {exc.code} ({model}): {err_detail}"
                    if exc.code == 503 and attempt == 0:
                        _time.sleep(2)
                        continue
                    break
                except Exception as exc:
                    last_err = f"{model}: {exc}"
                    break

    groq_results, groq_err = _call_groq_batch(prompt)
    if groq_results:
        scored_map = {}
        for item in groq_results:
            idx = int(item.get("index", -1))
            reply_text = str(item.get("draft_reply") or "").strip()
            if 0 <= idx < len(posts) and reply_text:
                scored_map[idx] = item
        return scored_map, "Scored via Groq fallback."

    return {}, groq_err or last_err


@app.get("/radar", response_class=HTMLResponse)
def buyer_radar_dashboard(request: Request, key: str = "", scan: int = 0):
    expected_admin = os.getenv("ADMIN_SECRET", "").strip()
    if expected_admin and key.strip() != expected_admin:
        raise HTTPException(status_code=403, detail="Unauthorized. Open /radar?key=YOUR_ADMIN_SECRET")

    store_url = f"{str(request.base_url).rstrip('/')}/store/codecraft"
    leads_html = "<p style='color:#64748b;'>Click <strong>Scan Live Feeds Now</strong> to find high-intent buyer leads across Stack Overflow, DEV.to & Hacker News.</p>"

    if scan == 1:
        posts, feed_errors = _fetch_recent_feed_posts()
        scored_map, llm_warning = _batch_score_posts_with_llm(posts, store_url)
        cards = []

        for idx, res in sorted(scored_map.items(), key=lambda kv: int(kv[1].get("score", 0)), reverse=True):
            score = int(res.get("score", 0))
            safe_reply = html.escape(str(res.get("draft_reply") or "").strip())
            if score < 7 or not safe_reply:
                continue
            p = posts[idx]
            safe_title = html.escape(p["title"])
            safe_src = html.escape(p["source"])
            safe_url = html.escape(p["url"], quote=True)
            safe_prod = html.escape(str(res.get("matched_product", "")))
            safe_reason = html.escape(str(res.get("reason", "")))
            cards.append(
                f"<div class='lead-card'>"
                f"<div class='meta'><span class='badge'>Score {score}/10</span> · <strong>{safe_src}</strong> · {safe_prod}</div>"
                f"<h3><a href='{safe_url}' target='_blank'>{safe_title}</a></h3>"
                f"<p class='reason'>{safe_reason}</p>"
                f"<textarea id='reply-{idx}' rows='4'>{safe_reply}</textarea>"
                f"<div class='actions'>"
                f"<button onclick=\"navigator.clipboard.writeText(document.getElementById('reply-{idx}').value); this.innerText='Copied!';\">Copy Reply</button>"
                f"<a class='open-btn' href='{safe_url}' target='_blank'>Open Thread →</a>"
                f"</div></div>"
            )

        status_line = f"<p style='font-size:13px;color:#475569;margin-bottom:14px;'>Scanned <strong>{len(posts)}</strong> posts in 1 batch · Found <strong>{len(cards)}</strong> high-intent leads (score ≥ 7).</p>"
        if llm_warning:
            is_info_fallback = llm_warning.startswith("Scored via fallback model") or llm_warning.startswith("Scored via Groq fallback")
            if is_info_fallback:
                status_line += (
                    f"<p style='font-size:12px;color:#0369a1;background:#f0f9ff;border:1px solid #bae6fd;"
                    f"padding:10px;border-radius:6px;'>Info: {html.escape(llm_warning)}</p>"
                )
            else:
                status_line += (
                    f"<p style='font-size:12px;color:#b91c1c;background:#fef2f2;border:1px solid #fecaca;"
                    f"padding:10px;border-radius:6px;'>LLM API Warning: {html.escape(llm_warning)}</p>"
                )
        if feed_errors:
            status_line += f"<p style='font-size:12px;color:#92400e;background:#fffbeb;padding:10px;border-radius:6px;'>Feed Note: {html.escape('; '.join(feed_errors[:2]))}</p>"

        leads_html = status_line + ("\n".join(cards) or "<p style='color:#64748b;'>No high-intent leads (score ≥ 7) in this batch—all low-relevance trivia posts were filtered out.</p>")

    safe_key = html.escape(key, quote=True)
    return f"""<!DOCTYPE html>
<html>
<head>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>CodeCraft Global Buyer Radar</title>
    <style>
        body {{ font-family: system-ui, sans-serif; background: #f8fafc; color: #0f172a; margin: 0; padding: 20px; }}
        .wrap {{ max-width: 760px; margin: 0 auto; }}
        .top {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; margin-bottom: 20px; }}
        .scan-btn {{ background: #0284c7; color: #fff; text-decoration: none; padding: 12px 18px; border-radius: 8px; font-weight: 600; }}
        .lead-card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 18px; margin-bottom: 16px; }}
        .meta {{ font-size: 12px; color: #475569; margin-bottom: 6px; }}
        .badge {{ background: #dcfce7; color: #166534; font-weight: 700; padding: 2px 8px; border-radius: 999px; }}
        h3 {{ margin: 6px 0; font-size: 16px; }}
        h3 a {{ color: #0f172a; text-decoration: none; }}
        .reason {{ font-size: 13px; color: #64748b; margin: 4px 0 10px; }}
        textarea {{ width: 100%; padding: 10px; border: 1px solid #cbd5e1; border-radius: 6px; font-family: inherit; font-size: 13px; box-sizing: border-box; }}
        .actions {{ display: flex; gap: 10px; margin-top: 10px; }}
        button, .open-btn {{ background: #0f172a; color: #fff; border: none; padding: 8px 14px; border-radius: 6px; font-size: 13px; font-weight: 600; cursor: pointer; text-decoration: none; }}
        .open-btn {{ background: #0284c7; }}
    </style>
</head>
<body>
    <div class="wrap">
        <div class="top">
            <h1 style="margin:0;font-size:22px;">🎯 Global Buyer Radar</h1>
            <a class="scan-btn" href="/radar?key={safe_key}&scan=1">Scan Live Feeds Now</a>
        </div>
        {leads_html}
    </div>
</body>
</html>"""
