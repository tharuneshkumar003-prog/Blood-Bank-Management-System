"""
LifeFlow Blood Bank Management System  —  app.py
=================================================
NEW FEATURES ADDED:
  1. ML Demand Prediction   — scikit-learn LinearRegression on last 30 days of requests
  2. Emergency Email Alerts — Flask-Mail auto-emails matching donors when rare blood type requested
  3. PDF Report Generation  — ReportLab generates a styled downloadable Admin report

SETUP:
  pip install flask flask-mail mysql-connector-python scikit-learn numpy reportlab

  For email alerts set environment variables before running:
    set MAIL_USERNAME=yourapp@gmail.com
    set MAIL_PASSWORD=your_16char_gmail_app_password
  (Generate an App Password at https://myaccount.google.com/apppasswords)
"""

import io
import os
from datetime import datetime, timedelta

import numpy as np
import mysql.connector
from flask import Flask, render_template, request, redirect, url_for, flash, session, send_file
from flask_mail import Mail, Message
from sklearn.linear_model import LinearRegression

# ── ReportLab ────────────────────────────────────────────────
from reportlab.lib             import colors
from reportlab.lib.enums       import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes   import A4
from reportlab.lib.styles      import ParagraphStyle
from reportlab.lib.units       import cm
from reportlab.platypus        import (
    HRFlowable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
)

# ════════════════════════════════════════════════════════════
#  APP & CONFIG
# ════════════════════════════════════════════════════════════

app = Flask(__name__)
app.secret_key = "super_secret_blood_bank_key"

# ── Database ─────────────────────────────────────────────────
db_config = {
    "host":     "localhost",
    "user":     "root",
    "password": "@123",     # <-- YOUR MYSQL PASSWORD HERE
    "database": "blood_bank_db",
}

# ── Flask-Mail (Gmail SMTP) ───────────────────────────────────
# Use environment variables so credentials never live in source code.
# Windows:  set MAIL_USERNAME=you@gmail.com  &&  set MAIL_PASSWORD=xxxx
# Linux:  export MAIL_USERNAME=you@gmail.com  &&  export MAIL_PASSWORD=xxxx
app.config["MAIL_SERVER"]         = "smtp.gmail.com"
app.config["MAIL_PORT"]           = 587
app.config["MAIL_USE_TLS"]        = True
app.config["MAIL_USERNAME"]       = os.environ.get("MAIL_USERNAME", "your_email@gmail.com")
app.config["MAIL_PASSWORD"]       = os.environ.get("MAIL_PASSWORD", "your_app_password")
app.config["MAIL_DEFAULT_SENDER"] = ("LifeFlow Blood Bank", app.config["MAIL_USERNAME"])

mail = Mail(app)

# All blood groups trigger emergency donor alerts


# ════════════════════════════════════════════════════════════
#  DB HELPER
# ════════════════════════════════════════════════════════════

def get_db():
    return mysql.connector.connect(**db_config)


# ════════════════════════════════════════════════════════════
#  FEATURE 1 — ML DEMAND PREDICTION
# ════════════════════════════════════════════════════════════

def run_ml_demand_prediction():
    """
    Pulls the last 30 days of Blood_Requests from the DB, groups demand by
    blood_group per day, trains a separate LinearRegression model per blood
    group, then predicts total demand for the NEXT 7 days.

    Returns a list (sorted by worst shortage first) of dicts:
      {
        blood_group:        str,   e.g. "O-"
        current_stock:      int,   ml in inventory right now
        predicted_demand:   int,   predicted ml needed next 7 days
        predicted_shortage: int,   max(0, predicted_demand - current_stock)
        trend:              str,   "rising" | "stable" | "falling"
      }
    """
    predictions = []
    try:
        conn   = get_db()
        cursor = conn.cursor(dictionary=True)

        # ── 30-day daily demand per blood group ──────────────
        cursor.execute("""
            SELECT
                DATE(request_date)          AS req_day,
                blood_group,
                SUM(quantity_needed_ml)     AS daily_ml
            FROM Blood_Requests
            WHERE request_date >= DATE_SUB(CURDATE(), INTERVAL 30 DAY)
            GROUP BY DATE(request_date), blood_group
            ORDER BY req_day ASC
        """)
        rows = cursor.fetchall()

        # ── Current inventory ─────────────────────────────────
        cursor.execute("SELECT blood_group, quantity_ml FROM Blood_Inventory")
        inventory = {r["blood_group"]: r["quantity_ml"] for r in cursor.fetchall()}

        cursor.close()
        conn.close()

        if not rows:
            return []

        # Build integer day-index map (day 0 = oldest day in window)
        all_dates  = sorted({r["req_day"] for r in rows})
        date_index = {d: i for i, d in enumerate(all_dates)}

        # Group series by blood_group
        series_map = {bg: {} for bg in inventory}
        for r in rows:
            bg = r["blood_group"]
            if bg in series_map:
                series_map[bg][r["req_day"]] = float(r["daily_ml"])

        for bg, series in series_map.items():
            current_stock = inventory.get(bg, 0)

            if len(series) < 3:
                # Fallback: simple average × 7
                avg = sum(series.values()) / len(series) if series else 0
                predicted_7d = avg * 7
                slope = 0.0
            else:
                X = np.array([[date_index[d]] for d in sorted(series)])
                y = np.array([series[d]       for d in sorted(series)])

                model = LinearRegression()
                model.fit(X, y)

                last_idx     = max(date_index.values())
                future_X     = np.array([[last_idx + i] for i in range(1, 8)])
                future_preds = model.predict(future_X)
                predicted_7d = float(np.sum(np.clip(future_preds, 0, None)))
                slope        = float(model.coef_[0])

            shortage = max(0, predicted_7d - current_stock)
            trend    = "rising" if slope > 50 else ("falling" if slope < -50 else "stable")

            predictions.append({
                "blood_group":        bg,
                "current_stock":      current_stock,
                "predicted_demand":   round(predicted_7d),
                "predicted_shortage": round(shortage),
                "trend":              trend,
            })

        # Worst shortage first
        predictions.sort(key=lambda p: p["predicted_shortage"], reverse=True)

    except Exception as exc:
        print(f"[ML Error] {exc}")

    return predictions


# ════════════════════════════════════════════════════════════
#  FEATURE 2 — EMERGENCY EMAIL ALERT
# ════════════════════════════════════════════════════════════

def send_emergency_donor_alert(blood_group: str, hospital_name: str, volume_ml: int):
    """
    Finds every eligible donor (correct blood group + last donation >= 56 days ago)
    and sends them a branded HTML emergency email.
    Returns (sent_count: int, error: str|None).
    """
    try:
        conn   = get_db()
        cursor = conn.cursor(dictionary=True)

        cursor.execute("""
            SELECT u.name, u.email
            FROM   Users  u
            JOIN   Donors d ON u.user_id = d.user_id
            WHERE  d.blood_group = %s
              AND  u.role  = 'Donor'
              AND  u.email IS NOT NULL
              AND (
                  d.last_donation_date IS NULL
                  OR d.last_donation_date <= DATE_SUB(CURDATE(), INTERVAL 56 DAY)
              )
        """, (blood_group,))
        donors = cursor.fetchall()
        cursor.close()
        conn.close()

        if not donors:
            return 0, None

        sent = 0
        for donor in donors:
            html = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="UTF-8">
  <style>
    body      {{ margin:0; padding:0; background:#0D0D0F; font-family:'Segoe UI',Arial,sans-serif; color:#F0F0F4; }}
    .wrapper  {{ max-width:580px; margin:40px auto; background:#16161B;
                border:1px solid rgba(192,21,42,.35); border-radius:16px; overflow:hidden; }}
    .header   {{ background:linear-gradient(135deg,#8B0E1E,#C0152A);
                padding:36px 40px; text-align:center; }}
    .header h1{{ margin:0; color:#fff; font-size:22px; letter-spacing:-.5px; }}
    .header p {{ margin:6px 0 0; color:rgba(255,255,255,.7); font-size:13px; }}
    .body     {{ padding:36px 40px; }}
    .badge    {{ display:inline-block; background:rgba(192,21,42,.2);
                border:1px solid rgba(192,21,42,.5); color:#E8192F;
                padding:8px 24px; border-radius:999px; font-size:26px; font-weight:700;
                letter-spacing:2px; margin:18px 0; }}
    .box      {{ background:rgba(192,21,42,.1); border:1px solid rgba(192,21,42,.25);
                border-radius:10px; padding:18px 22px; margin:20px 0; }}
    p         {{ color:#8E8EA0; line-height:1.75; margin:0 0 14px; }}
    strong    {{ color:#F0F0F4; }}
    .cta      {{ display:block; background:#C0152A; color:#fff; text-align:center;
                padding:15px 28px; border-radius:10px; font-weight:700; font-size:16px;
                text-decoration:none; margin:28px 0 10px; }}
    .footer   {{ border-top:1px solid rgba(255,255,255,.07); padding:20px 40px;
                font-size:11px; color:#56566A; text-align:center; }}
  </style>
</head>
<body>
  <div class="wrapper">
    <div class="header">
      <h1>🩸 LifeFlow — Emergency Donor Alert</h1>
      <p>Urgent rare blood type request</p>
    </div>
    <div class="body">
      <p>Dear <strong>{donor['name']}</strong>,</p>
      <p>
        <strong>{hospital_name}</strong> has submitted an urgent request for a
        <strong>rare blood type</strong>. Your blood group matches this critical need:
      </p>
      <div style="text-align:center;">
        <div class="badge">{blood_group}</div>
      </div>
      <div class="box">
        <p style="margin:0;">
          <strong>Hospital:</strong> {hospital_name}<br>
          <strong>Blood Group Needed:</strong> {blood_group}<br>
          <strong>Volume Requested:</strong> {volume_ml} ml<br>
          <strong>Urgency:</strong>
          <span style="color:#E8192F;font-weight:700;">HIGH — Rare Blood Type</span>
        </p>
      </div>
      <p>
        As a registered <strong>{blood_group}</strong> donor you are one of very few people
        who can help. A single 500 ml donation could save a life today.
      </p>
      <a href="#" class="cta">I Want to Donate →</a>
      <p style="font-size:12px;color:#56566A;">
        Please ignore this alert if you have donated in the last 56 days,
        are unwell, or are on medication that prevents donation.
      </p>
    </div>
    <div class="footer">
      LifeFlow Blood Bank · Automated Emergency Alert ·
      You receive this because you are a registered {blood_group} donor.
    </div>
  </div>
</body>
</html>"""

            msg = Message(
                subject=f"🚨 URGENT: {blood_group} Blood Needed — LifeFlow Emergency Alert",
                recipients=[donor["email"]],
                html=html,
            )
            mail.send(msg)
            sent += 1

        return sent, None

    except Exception as exc:
        print(f"[Email Error] {exc}")
        return 0, str(exc)


# ════════════════════════════════════════════════════════════
#  FEATURE 3 — PDF REPORT GENERATION
# ════════════════════════════════════════════════════════════

def generate_admin_pdf_report():
    """
    Builds a fully styled PDF report using ReportLab with three sections:
      • Live Blood Inventory  (with status indicators + bar chart column)
      • ML Demand Forecast    (7-day predictions per blood group)
      • Approved Requests     (last 7 days, totals)

    Returns a BytesIO buffer suitable for Flask send_file().
    """
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=2.0 * cm, rightMargin=2.0 * cm,
        topMargin=2.2 * cm,  bottomMargin=2.2 * cm,
        title="LifeFlow Blood Bank Report",
    )
    W, _ = A4

    # ── Colours ──────────────────────────────────────────────
    CR      = colors.HexColor("#C0152A")   # crimson
    CR_DK   = colors.HexColor("#8B0E1E")   # crimson dark
    DARK    = colors.HexColor("#0D0D0F")
    CARD    = colors.HexColor("#16161B")
    ELEV    = colors.HexColor("#1D1D24")
    BORDER  = colors.HexColor("#2E2E3A")
    TXT     = colors.HexColor("#F0F0F4")
    MUTED   = colors.HexColor("#8E8EA0")
    OK      = colors.HexColor("#1BB86A")
    WARN    = colors.HexColor("#F0970A")
    ERR     = colors.HexColor("#E8192F")
    WHITE   = colors.white

    # ── Style factory ────────────────────────────────────────
    def S(name, **kw):
        base = dict(fontName="Helvetica", fontSize=9, textColor=TXT, leading=13)
        base.update(kw)
        return ParagraphStyle(name, **base)

    s_title  = S("t",  fontName="Helvetica-Bold", fontSize=24, textColor=WHITE,
                       alignment=TA_CENTER, leading=30)
    s_sub    = S("sb", fontSize=10, textColor=MUTED, alignment=TA_CENTER, leading=14)
    s_ts     = S("ts", fontSize=8,  textColor=colors.HexColor("#56566A"), alignment=TA_CENTER)
    s_h2     = S("h2", fontName="Helvetica-Bold", fontSize=13, textColor=TXT,
                       leading=18, spaceBefore=4)
    s_cell   = S("c",  fontSize=9,  textColor=TXT,  leading=12)
    s_csm    = S("csm",fontSize=8,  textColor=MUTED, leading=11)
    s_cc     = S("cc", fontSize=9,  textColor=TXT,  alignment=TA_CENTER, leading=12)
    s_ok     = S("ok", fontName="Helvetica-Bold", fontSize=9, textColor=OK,   alignment=TA_CENTER, leading=12)
    s_warn   = S("wn", fontName="Helvetica-Bold", fontSize=9, textColor=WARN, alignment=TA_CENTER, leading=12)
    s_err    = S("er", fontName="Helvetica-Bold", fontSize=9, textColor=ERR,  alignment=TA_CENTER, leading=12)

    def s_dyn(name, color, center=True):
        return S(name, fontSize=9, textColor=color,
                 alignment=(TA_CENTER if center else TA_LEFT), leading=12)

    story = []

    # ── HEADER BANNER ────────────────────────────────────────
    banner = Table(
        [[Paragraph("🩸  LifeFlow Blood Bank", s_title)]],
        colWidths=[doc.width],
    )
    banner.setStyle(TableStyle([
        ("BACKGROUND",    (0,0),(-1,-1), CR_DK),
        ("TOPPADDING",    (0,0),(-1,-1), 22),
        ("BOTTOMPADDING", (0,0),(-1,-1), 14),
        ("LEFTPADDING",   (0,0),(-1,-1), 20),
        ("RIGHTPADDING",  (0,0),(-1,-1), 20),
    ]))
    story += [banner,
              Spacer(1, .25*cm),
              Paragraph("Admin Operational Report  &amp;  ML Demand Forecast", s_sub),
              Spacer(1, .1*cm),
              Paragraph(f"Generated: {datetime.now().strftime('%A, %d %B %Y at %H:%M')}", s_ts),
              Spacer(1, .4*cm)]

    def section(title, icon=""):
        story.append(HRFlowable(width="100%", thickness=0.8, color=BORDER, spaceAfter=5))
        story.append(Paragraph(f"{icon}  {title}", s_h2))
        story.append(Spacer(1, .2*cm))

    def tbl_style():
        return [
            ("BACKGROUND",    (0,0), (-1,0), ELEV),
            ("FONTNAME",      (0,0), (-1,0), "Helvetica-Bold"),
            ("FONTSIZE",      (0,0), (-1,0), 8),
            ("FONTNAME",      (0,1), (-1,-1),"Helvetica"),
            ("FONTSIZE",      (0,1), (-1,-1), 9),
            ("ROWBACKGROUNDS",(0,1), (-1,-1),[CARD, ELEV]),
            ("GRID",          (0,0), (-1,-1), 0.4, BORDER),
            ("LEFTPADDING",   (0,0), (-1,-1), 8),
            ("RIGHTPADDING",  (0,0), (-1,-1), 8),
            ("TOPPADDING",    (0,0), (-1,-1), 7),
            ("BOTTOMPADDING", (0,0), (-1,-1), 7),
            ("VALIGN",        (0,0), (-1,-1),"MIDDLE"),
            ("TEXTCOLOR",     (0,0), (-1,-1), TXT),
        ]

    # ── FETCH DATA ───────────────────────────────────────────
    try:
        conn   = get_db()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT * FROM Blood_Inventory ORDER BY blood_group")
        inventory = cursor.fetchall()
        cursor.execute("""
            SELECT r.request_id, u.name AS hospital_name,
                   r.blood_group, r.quantity_needed_ml, r.request_date, r.status
            FROM   Blood_Requests r
            JOIN   Users u ON r.hospital_user_id = u.user_id
            WHERE  r.status = 'Approved'
              AND  r.request_date >= DATE_SUB(CURDATE(), INTERVAL 7 DAY)
            ORDER BY r.request_date DESC
        """)
        approved = cursor.fetchall()
        cursor.execute("""
            SELECT name AS hospital_name, email, contact_number
            FROM   Users
            WHERE  role = 'Hospital'
            ORDER  BY name
        """)
        hospitals = cursor.fetchall()
        cursor.close(); conn.close()
    except Exception as exc:
        print(f"[PDF DB] {exc}")
        inventory = []; approved = []; hospitals = []

    ml = run_ml_demand_prediction()

    # ══ SECTION 1: INVENTORY ════════════════════════════════
    section("Live Blood Inventory", "🩸")

    total_ml = sum(r["quantity_ml"] for r in inventory)
    story.append(Paragraph(
        f"Total stock: <b>{total_ml:,} ml</b> ({total_ml/1000:.1f} L)  |  "
        f"Blood groups tracked: <b>{len(inventory)}</b>",
        s_csm
    ))
    story.append(Spacer(1, .2*cm))

    if inventory:
        hdr = [Paragraph(h, s_csm) for h in
               ["Blood Group","Stock (ml)","Litres","Status","Level"]]
        rows = [hdr]
        for item in inventory:
            ml_val = item["quantity_ml"]
            pct    = min(int(ml_val / 5000 * 100), 100)
            bar    = ("█" * (pct // 10)) + ("░" * (10 - pct // 10))
            if   ml_val < 500:  st = Paragraph("⚠ Low",   s_err)
            elif ml_val > 3000: st = Paragraph("✓ Good",  s_ok)
            else:               st = Paragraph("~ OK",    s_warn)
            rows.append([
                Paragraph(f"<b>{item['blood_group']}</b>", s_dyn("bg", CR)),
                Paragraph(f"{ml_val:,}", s_cc),
                Paragraph(f"{ml_val/1000:.2f}", s_cc),
                st,
                Paragraph(f"<font color='#C0152A'>{bar}</font>", s_cell),
            ])
        cw = [2.5*cm, 3*cm, 2.5*cm, 2.5*cm, None]
        cw[-1] = doc.width - sum(cw[:-1])
        t = Table(rows, colWidths=cw, repeatRows=1)
        t.setStyle(TableStyle(tbl_style()))
        story.append(t)
    else:
        story.append(Paragraph("No inventory data.", s_csm))

    # ══ SECTION 2: ML FORECAST ══════════════════════════════
    story.append(Spacer(1, .3*cm))
    section("ML Demand Forecast — Next 7 Days", "🤖")

    story.append(Paragraph(
        "Predictions use <b>Linear Regression (scikit-learn)</b> trained on the last "
        "30 days of hospital requests.  A positive shortage means current stock is "
        "projected to be insufficient.",
        s_csm
    ))
    story.append(Spacer(1, .2*cm))

    if ml:
        hdr2 = [Paragraph(h, s_csm) for h in
                ["Blood Group","Stock (ml)","Pred. Demand","Shortage","Trend","Risk"]]
        rows2 = [hdr2]
        for p in ml:
            sh = p["predicted_shortage"]
            if   sh > 1000: risk = Paragraph("🔴 HIGH",   s_err)
            elif sh > 0:    risk = Paragraph("🟡 MEDIUM", s_warn)
            else:           risk = Paragraph("🟢 OK",     s_ok)
            tr_map   = {"rising":"↑ Rising","stable":"→ Stable","falling":"↓ Falling"}
            tr_color = {"rising":ERR, "stable":MUTED, "falling":OK}
            trend    = Paragraph(tr_map.get(p["trend"],"—"),
                                 s_dyn("tr", tr_color.get(p["trend"], MUTED)))
            sh_para  = Paragraph(
                f"<b>{sh:,}</b>" if sh > 0 else "—",
                s_dyn("sh", ERR if sh > 0 else OK)
            )
            rows2.append([
                Paragraph(f"<b>{p['blood_group']}</b>", s_dyn("bg2", CR)),
                Paragraph(f"{p['current_stock']:,}", s_cc),
                Paragraph(f"{p['predicted_demand']:,}", s_cc),
                sh_para, trend, risk,
            ])
        cw2 = [2.3*cm, 3*cm, 3.2*cm, 3*cm, 2.8*cm, None]
        cw2[-1] = doc.width - sum(cw2[:-1])
        t2 = Table(rows2, colWidths=cw2, repeatRows=1)
        t2.setStyle(TableStyle(tbl_style()))
        story.append(t2)
    else:
        story.append(Paragraph(
            "Insufficient request history for predictions (need ≥3 days per blood group).",
            s_csm
        ))

    # ══ SECTION 3: APPROVED REQUESTS ════════════════════════
    story.append(Spacer(1, .3*cm))
    section("Approved Hospital Requests — Last 7 Days", "✅")

    if approved:
        total_dispatched = sum(r["quantity_needed_ml"] for r in approved)
        story.append(Paragraph(
            f"<b>{len(approved)}</b> requests approved this week — "
            f"<b>{total_dispatched:,} ml</b> dispatched total.",
            s_csm
        ))
        story.append(Spacer(1, .2*cm))
        hdr3 = [Paragraph(h, s_csm) for h in
                ["Req #","Hospital","Blood Group","Volume (ml)","Date"]]
        rows3 = [hdr3]
        for r in approved:
            dt = r["request_date"].strftime("%d %b %Y") if r["request_date"] else "—"
            rows3.append([
                Paragraph(f"#{r['request_id']}", s_csm),
                Paragraph(r["hospital_name"],    s_cell),
                Paragraph(f"<b>{r['blood_group']}</b>", s_dyn("bg3", CR)),
                Paragraph(f"{r['quantity_needed_ml']:,}", s_cc),
                Paragraph(dt, s_csm),
            ])
        cw3 = [1.8*cm, None, 3*cm, 3*cm, 3*cm]
        cw3[1] = doc.width - sum(c for c in cw3 if c)
        t3 = Table(rows3, colWidths=cw3, repeatRows=1)
        t3.setStyle(TableStyle(tbl_style()))
        story.append(t3)
    else:
        story.append(Paragraph("No approved requests in the last 7 days.", s_csm))

    # ══ SECTION 4: REGISTERED HOSPITALS ═════════════════════
    story.append(Spacer(1, .3*cm))
    section("Registered Hospitals", "🏥")

    if hospitals:
        hdr4 = [Paragraph(h, s_csm) for h in
                ["Hospital Name", "Email", "Contact", "Registered"]]
        rows4 = [hdr4]
        for h in hospitals:
            reg_date = "—"
            rows4.append([
                Paragraph(f"<b>{h['hospital_name']}</b>", s_cell),
                Paragraph(h["email"]          or "—",     s_csm),
                Paragraph(h["contact_number"] or "—",     s_csm),
                Paragraph(reg_date,                        s_csm),
            ])
        cw4 = [None, 5.5*cm, 3*cm, 3*cm]
        cw4[0] = doc.width - sum(c for c in cw4 if c)
        t4 = Table(rows4, colWidths=cw4, repeatRows=1)
        t4.setStyle(TableStyle(tbl_style()))
        story.append(t4)
    else:
        story.append(Paragraph("No hospitals registered yet.", s_csm))

    # ── FOOTER ───────────────────────────────────────────────
    story += [
        Spacer(1, .8*cm),
        HRFlowable(width="100%", thickness=0.4, color=BORDER, spaceAfter=6),
        Paragraph(
            f"LifeFlow Blood Bank Management System  |  "
            f"Generated {datetime.now().strftime('%d %b %Y %H:%M')}  |  CONFIDENTIAL",
            s_ts,
        ),
    ]

    doc.build(story)
    buf.seek(0)
    return buf


# ════════════════════════════════════════════════════════════
#  AUTH ROUTES  (unchanged from original)
# ════════════════════════════════════════════════════════════

@app.route("/")
def index():
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email    = request.form["email"]
        password = request.form["password"]
        role     = request.form["role"]
        try:
            conn   = get_db()
            cursor = conn.cursor(dictionary=True)
            cursor.execute(
                "SELECT * FROM Users WHERE email=%s AND password_hash=%s AND role=%s",
                (email, password, role),
            )
            user = cursor.fetchone()
            cursor.close(); conn.close()
            if user:
                session["user_id"] = user["user_id"]
                session["name"]    = user["name"]
                session["role"]    = user["role"]
                if role == "Admin":    return redirect(url_for("admin_dashboard"))
                if role == "Donor":   return redirect(url_for("donor_dashboard"))
                if role == "Hospital":return redirect(url_for("hospital_dashboard"))
            else:
                return render_template("login.html", error="Invalid Email, Password, or Role.")
        except mysql.connector.Error as err:
            return render_template("login.html", error="Database Connection Error.")
    return render_template("login.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        name   = request.form["name"];   email  = request.form["email"]
        pwd    = request.form["password"];contact= request.form["contact"]
        bg     = request.form["blood_group"]
        age    = request.form["age"];    weight = request.form["weight"]
        try:
            conn   = get_db(); cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO Users (name,email,password_hash,role,contact_number) VALUES (%s,%s,%s,'Donor',%s)",
                (name, email, pwd, contact),
            )
            uid = cursor.lastrowid
            cursor.execute(
                "INSERT INTO Donors (user_id,blood_group,age,weight) VALUES (%s,%s,%s,%s)",
                (uid, bg, age, weight),
            )
            conn.commit(); cursor.close(); conn.close()
            flash("Registration successful! Please log in.", "success")
            return redirect(url_for("login"))
        except mysql.connector.IntegrityError:
            return render_template("register.html", error="Email already registered.")
        except mysql.connector.Error:
            return render_template("register.html", error="A database error occurred.")
    return render_template("register.html")


@app.route("/register_hospital", methods=["POST"])
def register_hospital():
    """Hospital registration — uses hospital_name as the Users.name field."""
    hospital_name = request.form["hospital_name"]
    email         = request.form["email"]
    password      = request.form["password"]
    contact       = request.form["contact"]
    try:
        conn   = get_db()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO Users (name, email, password_hash, role, contact_number) "
            "VALUES (%s, %s, %s, 'Hospital', %s)",
            (hospital_name, email, password, contact),
        )
        conn.commit()
        cursor.close()
        conn.close()
        flash(f"Hospital '{hospital_name}' registered successfully! Please log in.", "success")
        return redirect(url_for("login"))
    except mysql.connector.IntegrityError:
        return render_template("register.html", error="This email is already registered.")
    except mysql.connector.Error as err:
        print(f"DB Error: {err}")
        return render_template("register.html", error="A database error occurred.")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ════════════════════════════════════════════════════════════
#  ADMIN ROUTES
# ════════════════════════════════════════════════════════════

@app.route("/admin_dashboard")
def admin_dashboard():
    if "user_id" not in session or session["role"] != "Admin":
        return redirect(url_for("login"))
    try:
        conn   = get_db(); cursor = conn.cursor(dictionary=True)

        cursor.execute("SELECT * FROM Blood_Inventory")
        inventory_data = cursor.fetchall()

        cursor.execute("""
            SELECT r.request_id, u.name AS hospital_name,
                   r.blood_group, r.quantity_needed_ml, r.request_date
            FROM   Blood_Requests r
            JOIN   Users u ON r.hospital_user_id = u.user_id
            WHERE  r.status = 'Pending'
        """)
        pending_requests = cursor.fetchall()

        cursor.execute("""
            SELECT u.name, u.email, u.contact_number,
                   d.blood_group, d.age, d.weight, d.last_donation_date
            FROM   Users u
            JOIN   Donors d ON u.user_id = d.user_id
            WHERE  u.role = 'Donor'
        """)
        donors_data = cursor.fetchall()

        # Registered hospitals with names
        cursor.execute("""
            SELECT user_id, name AS hospital_name, email, contact_number
            FROM   Users
            WHERE  role = 'Hospital'
            ORDER  BY name
        """)
        hospitals_data = cursor.fetchall()

        cursor.close(); conn.close()

        # ── FEATURE 1: ML predictions ─────────────────────────
        ml_predictions = run_ml_demand_prediction()

        forecast = (
            ml_predictions[0]
            if ml_predictions and ml_predictions[0]["predicted_shortage"] > 0
            else None
        )

        return render_template(
            "admin_dashboard.html",
            name=session["name"],
            inventory=inventory_data,
            requests=pending_requests,
            donors=donors_data,
            hospitals=hospitals_data,
            forecast=forecast,
            ml_predictions=ml_predictions,
        )
    except mysql.connector.Error as err:
        return f"Database error: {err}"


@app.route("/update_stock", methods=["POST"])
def update_stock():
    if "user_id" not in session or session["role"] != "Admin":
        return redirect(url_for("login"))
    blood_group = request.form["blood_group"]
    action      = request.form["action"]
    volume      = int(request.form["volume"])
    try:
        conn = get_db(); cursor = conn.cursor()
        if action == "add":
            cursor.execute(
                "UPDATE Blood_Inventory SET quantity_ml=quantity_ml+%s WHERE blood_group=%s",
                (volume, blood_group),
            )
            flash(f"Added {volume} ml to {blood_group}.", "success")
        elif action == "subtract":
            cursor.execute(
                "UPDATE Blood_Inventory SET quantity_ml=GREATEST(0,quantity_ml-%s) WHERE blood_group=%s",
                (volume, blood_group),
            )
            flash(f"Removed {volume} ml from {blood_group}.", "success")
        conn.commit(); cursor.close(); conn.close()
    except mysql.connector.Error:
        flash("Error updating stock.", "error")
    return redirect(url_for("admin_dashboard"))


@app.route("/process_request", methods=["POST"])
def process_request():
    if "user_id" not in session or session["role"] != "Admin":
        return redirect(url_for("login"))
    req_id  = request.form["request_id"]
    action  = request.form["action"]
    bg      = request.form.get("blood_group")
    volume  = int(request.form.get("volume", 0))
    try:
        conn = get_db(); cursor = conn.cursor(dictionary=True)
        if action == "approve":
            cursor.execute(
                "SELECT quantity_ml FROM Blood_Inventory WHERE blood_group=%s", (bg,)
            )
            stock = cursor.fetchone()
            if stock and stock["quantity_ml"] >= volume:
                cursor.execute(
                    "UPDATE Blood_Inventory SET quantity_ml=quantity_ml-%s WHERE blood_group=%s",
                    (volume, bg),
                )
                cursor.execute(
                    "UPDATE Blood_Requests SET status='Approved' WHERE request_id=%s", (req_id,)
                )
                flash(f"Approved request #{req_id}.", "success")
            else:
                flash("Not enough stock to approve this request!", "error")
        elif action == "reject":
            cursor.execute(
                "UPDATE Blood_Requests SET status='Rejected' WHERE request_id=%s", (req_id,)
            )
            flash(f"Rejected request #{req_id}.", "success")
        conn.commit(); cursor.close(); conn.close()
    except mysql.connector.Error:
        flash("Database error while processing request.", "error")
    return redirect(url_for("admin_dashboard"))


# ── FEATURE 3: PDF download route ────────────────────────────
@app.route("/download_report")
def download_report():
    if "user_id" not in session or session["role"] != "Admin":
        return redirect(url_for("login"))
    try:
        buf      = generate_admin_pdf_report()
        filename = f"LifeFlow_Report_{datetime.now().strftime('%Y%m%d_%H%M')}.pdf"
        return send_file(buf, as_attachment=True,
                         download_name=filename, mimetype="application/pdf")
    except Exception as exc:
        print(f"[PDF Route] {exc}")
        flash("Could not generate PDF report. Please try again.", "error")
        return redirect(url_for("admin_dashboard"))


# ════════════════════════════════════════════════════════════
#  DONOR ROUTES  (unchanged)
# ════════════════════════════════════════════════════════════

@app.route("/donor_dashboard")
def donor_dashboard():
    if "user_id" not in session or session["role"] != "Donor":
        return redirect(url_for("login"))
    try:
        conn   = get_db()
        cursor = conn.cursor(dictionary=True)

        # Donor profile
        cursor.execute("SELECT * FROM Donors WHERE user_id=%s", (session["user_id"],))
        donor_info = cursor.fetchone()

        # Donation history — every time they logged a donation we track via Blood_Inventory
        # We reconstruct history from Blood_Requests where donor matched, but since we only
        # store last_donation_date we build a simulated history log.
        # Real history: query a DonationLog table if it exists, else show what we have.
        cursor.execute("""
            SELECT last_donation_date
            FROM   Donors
            WHERE  user_id = %s
        """, (session["user_id"],))
        donation_row = cursor.fetchone()

        # Compute eligibility: 56 days after last donation
        from datetime import date, timedelta
        today          = date.today()
        last_date      = donation_row["last_donation_date"] if donation_row else None
        eligible_date  = (last_date + timedelta(days=56)) if last_date else None
        days_remaining = (eligible_date - today).days if eligible_date and eligible_date > today else 0
        is_eligible    = (last_date is None) or (today >= eligible_date)

        # Progress toward next eligibility (0-100)
        if last_date and eligible_date:
            elapsed     = (today - last_date).days
            progress    = min(int(elapsed / 56 * 100), 100)
        else:
            progress    = 100

        # Fetch all registered hospitals to show on the map
        cursor.execute("""
            SELECT name AS hospital_name, email, contact_number
            FROM   Users
            WHERE  role = 'Hospital'
            ORDER  BY name
        """)
        nearby_hospitals = cursor.fetchall()

        cursor.close()
        conn.close()

        return render_template(
            "donor_dashboard.html",
            name=session["name"],
            donor_info=donor_info,
            last_donation_date=last_date,
            eligible_date=eligible_date,
            days_remaining=days_remaining,
            is_eligible=is_eligible,
            progress=progress,
            today=today,
            nearby_hospitals=nearby_hospitals,
        )
    except mysql.connector.Error as err:
        return f"Database Error: {err}"


@app.route("/log_donation", methods=["POST"])
def log_donation():
    if "user_id" not in session or session["role"] != "Donor":
        return redirect(url_for("login"))
    bg = request.form["blood_group"]
    try:
        conn = get_db(); cursor = conn.cursor()
        cursor.execute(
            "UPDATE Donors SET last_donation_date=CURRENT_DATE() WHERE user_id=%s",
            (session["user_id"],),
        )
        cursor.execute(
            "UPDATE Blood_Inventory SET quantity_ml=quantity_ml+500 WHERE blood_group=%s", (bg,)
        )
        conn.commit(); cursor.close(); conn.close()
        flash("Thank you! 500 ml added to inventory.", "success")
    except mysql.connector.Error:
        flash("Could not log donation.", "error")
    return redirect(url_for("donor_dashboard"))


# ════════════════════════════════════════════════════════════
#  HOSPITAL ROUTES
# ════════════════════════════════════════════════════════════

@app.route("/hospital_dashboard")
def hospital_dashboard():
    if "user_id" not in session or session["role"] != "Hospital":
        return redirect(url_for("login"))
    try:
        conn   = get_db()
        cursor = conn.cursor(dictionary=True)

        # Fetch full hospital profile (name, email, contact)
        cursor.execute(
            "SELECT name, email, contact_number FROM Users WHERE user_id=%s",
            (session["user_id"],),
        )
        hospital_profile = cursor.fetchone()

        cursor.execute(
            "SELECT * FROM Blood_Requests WHERE hospital_user_id=%s ORDER BY request_date DESC",
            (session["user_id"],),
        )
        reqs = cursor.fetchall()
        cursor.close()
        conn.close()

        hospital_name    = hospital_profile["name"]           if hospital_profile else session["name"]
        hospital_email   = hospital_profile["email"]          if hospital_profile else ""
        hospital_contact = hospital_profile["contact_number"] if hospital_profile else ""

        # Keep session name in sync
        session["name"] = hospital_name

        return render_template(
            "hospital_dashboard.html",
            name=hospital_name,
            hospital_name=hospital_name,
            hospital_email=hospital_email,
            hospital_contact=hospital_contact,
            requests=reqs,
        )
    except mysql.connector.Error as err:
        return f"Database Error: {err}"


@app.route("/request_blood", methods=["POST"])
def request_blood():
    if "user_id" not in session or session["role"] != "Hospital":
        return redirect(url_for("login"))
    bg     = request.form["blood_group"]
    volume = int(request.form["volume"])
    h_id   = session["user_id"]
    try:
        conn = get_db(); cursor = conn.cursor(dictionary=True)
        cursor.execute(
            "INSERT INTO Blood_Requests (hospital_user_id,blood_group,quantity_needed_ml) VALUES (%s,%s,%s)",
            (h_id, bg, volume),
        )

        # Grab hospital name for the email body
        cursor.execute("SELECT name FROM Users WHERE user_id=%s", (h_id,))
        row           = cursor.fetchone()
        hospital_name = row["name"] if row else "A Hospital"

        conn.commit(); cursor.close(); conn.close()
        flash(f"Blood request for {volume} ml of {bg} submitted successfully.", "success")

        # ── FEATURE 2: Email alert sent for ALL blood group requests ──
        sent, err = send_emergency_donor_alert(bg, hospital_name, volume)
        if sent > 0:
            flash(
                f"📧 Donor alert sent to {sent} eligible {bg} donor(s)!",
                "success",
            )
        elif err:
            print(f"[Email warning] {err}")

    except mysql.connector.Error:
        flash("Could not submit blood request.", "error")

    return redirect(url_for("hospital_dashboard"))


# ════════════════════════════════════════════════════════════
if __name__ == "__main__":
    app.run(debug=True)
