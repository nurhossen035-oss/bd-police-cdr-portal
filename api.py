"""BD Police CDR Intelligence Platform — FastAPI application."""

import io
import os
import re
import secrets
import urllib.parse
from datetime import datetime
from typing import Optional

import pandas as pd
from fastapi import FastAPI, UploadFile, File, HTTPException, Form, Cookie, Request
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

app = FastAPI(title="BD Police CDR Intelligence Platform")

# Set these as Render Environment Variables before production deployment.
ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASS = os.getenv("ADMIN_PASS", "police123")
CONTACT_NUMBER = os.getenv("CONTACT_NUMBER", "01828941367")
SESSION_SECRET = os.getenv("SESSION_SECRET", "CHANGE-ME-before-production-" + secrets.token_urlsafe(24))
SESSION_COOKIE = "cdr_session"
MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_BYTES", str(25 * 1024 * 1024)))
SESSION_SERIALIZER = URLSafeTimedSerializer(SESSION_SECRET, salt="cdr-session-v1")
ALLOWED_EXTENSIONS = {".csv", ".xlsx", ".xls"}

app.state.session_secret_configured = bool(os.getenv("SESSION_SECRET"))

INVALID_TOKENS = {"", "nan", "nat", "none", "null", "n/a", "na", "-"}


def valid_session(token: Optional[str]) -> bool:
    if not token:
        return False
    try:
        payload = SESSION_SERIALIZER.loads(token, max_age=8 * 60 * 60)
        return payload.get("authenticated") is True
    except (BadSignature, SignatureExpired, AttributeError):
        return False


def normalize_col(value):
    return re.sub(r"[^a-z0-9]", "", str(value).replace("\ufeff", "").strip().lower())


def find_col(columns, candidates):
    normalized = {normalize_col(c): c for c in columns if normalize_col(c)}
    for candidate in candidates:
        key = normalize_col(candidate)
        if key and key in normalized:
            return normalized[key]

    blocked_substrings = {"time", "date", "number", "party", "type", "id", "code"}
    for candidate in candidates:
        key = normalize_col(candidate)
        if len(key) >= 5 and key not in blocked_substrings:
            for norm, original in normalized.items():
                if key in norm:
                    return original
    return None


def header_score(columns):
    names = {normalize_col(c) for c in columns if normalize_col(c)}
    groups = [
        {
            "start", "startdttime", "startdatetime", "startdatetime1",
            "starttime", "start_time", "datetime", "calldatetime",
            "timestamp", "eventtimestamp", "callstarttime"
        },
        {"calldate", "date", "startdate", "eventdate", "transactiondate", "callingdate"},
        {"calltime", "time", "timeonly", "startclock", "eventclock", "callingtime"},
        {"bparty", "bpartya", "callednumber", "calledparty", "dialednumber", "otherparty", "destinationnumber"},
        {"duration", "durationsec", "callduration", "dur", "talktime", "holdingtime"},
        {"lac", "lacstarta", "cellid", "ci", "cistarta", "cgi", "imei", "imsi", "imsia"}
    ]
    return sum(1 for group in groups if names.intersection(group))


def read_uploaded_data(contents: bytes, ext: str) -> pd.DataFrame:
    candidates = []
    errors = []
    for skiprows in range(0, 8):
        try:
            if ext == ".csv":
                frame = None
                for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin1"):
                    try:
                        frame = pd.read_csv(
                            io.BytesIO(contents),
                            encoding=encoding,
                            sep=None,
                            engine="python",
                            skiprows=skiprows,
                            dtype=str
                        )
                        break
                    except (UnicodeDecodeError, pd.errors.ParserError, ValueError) as exc:
                        errors.append(str(exc))
                if frame is None:
                    continue
            elif ext in {".xlsx", ".xls"}:
                frame = pd.read_excel(
                    io.BytesIO(contents),
                    sheet_name=0,
                    skiprows=skiprows,
                    dtype=object
                )
            else:
                raise ValueError("শুধু CSV, XLSX অথবা XLS ফাইল গ্রহণযোগ্য।")

            if frame is not None and not frame.empty:
                frame = frame.dropna(axis=1, how="all").dropna(axis=0, how="all")
                if frame.empty:
                    continue
                frame.columns = [str(c).replace("\ufeff", "").strip() for c in frame.columns]
                score = header_score(frame.columns)
                candidates.append((score, -skiprows, frame))
        except ImportError as exc:
            if ext == ".xls":
                raise ValueError(
                    "পুরোনো .xls ফাইল পড়তে xlrd প্যাকেজ প্রয়োজন। requirements.txt আপডেট করে পুনরায় Deploy করুন।"
                ) from exc
            raise
        except Exception as exc:
            errors.append(str(exc))

    if not candidates:
        raise ValueError("ফাইলের হেডার বা ডেটা পড়া যায়নি। " + (errors[-1] if errors else ""))

    score, _, selected = max(candidates, key=lambda item: (item[0], item[1]))
    if score < 1:
        raise ValueError("CDR-এর প্রয়োজনীয় কলাম শনাক্ত করা যায়নি। ফাইলের প্রথম ৮টি সারিতে হেডার আছে কি না পরীক্ষা করুন।")
    return selected.reset_index(drop=True)


def _parse_digit_timestamp(digits: str):
    """Parse 8, 14, or 15+ digit YYYYMMDDHHMMSS... strings safely."""
    digits = re.sub(r"\D", "", str(digits or ""))
    if len(digits) >= 14:
        ts14 = digits[:14]
        dt = pd.to_datetime(ts14, format="%Y%m%d%H%M%S", errors="coerce")
        if pd.notna(dt):
            return pd.Timestamp(dt)
    if len(digits) == 8:
        dt = pd.to_datetime(digits, format="%Y%m%d", errors="coerce")
        if pd.notna(dt):
            return pd.Timestamp(dt)
    return pd.NaT


def parse_dt(value):
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return pd.NaT
    try:
        if pd.isna(value):
            return pd.NaT
    except (TypeError, ValueError):
        pass

    if isinstance(value, (pd.Timestamp, datetime)):
        dt = pd.to_datetime(value, errors="coerce")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if number <= 0:
            return pd.NaT
        if number.is_integer():
            int_val = int(number)
            digits = str(int_val)
            if len(digits) >= 14:
                dt = _parse_digit_timestamp(digits)
            elif len(digits) == 8:
                dt = pd.to_datetime(digits, format="%Y%m%d", errors="coerce")
            elif 20000 <= int_val <= 80000:
                dt = pd.to_datetime(int_val, unit="D", origin="1899-12-30", errors="coerce")
            else:
                return pd.NaT
        else:
            if 20000 <= number <= 80000:
                dt = pd.to_datetime(number, unit="D", origin="1899-12-30", errors="coerce")
            else:
                return pd.NaT
    else:
        raw = str(value).strip()
        if not raw or raw.lower() in INVALID_TOKENS or raw in {"0", "0.0"}:
            return pd.NaT

        if re.fullmatch(r"\d+(?:\.\d+)?[eE][+-]?\d+", raw):
            try:
                raw = format(int(float(raw)), "d")
            except (ValueError, OverflowError):
                return pd.NaT

        cleaned_num = re.sub(r"\.0$", "", raw)
        if re.fullmatch(r"\d{14,}", cleaned_num):
            dt = _parse_digit_timestamp(cleaned_num)
        elif re.fullmatch(r"\d{8}", cleaned_num):
            dt = pd.to_datetime(cleaned_num, format="%Y%m%d", errors="coerce")
        elif re.fullmatch(r"\d{4,6}(?:\.\d+)?", cleaned_num):
            try:
                serial = float(cleaned_num)
                dt = (
                    pd.to_datetime(serial, unit="D", origin="1899-12-30", errors="coerce")
                    if 20000 <= serial <= 80000
                    else pd.NaT
                )
            except (ValueError, OverflowError):
                dt = pd.NaT
        else:
            try:
                dt = pd.to_datetime(raw, errors="coerce", dayfirst=True, format="mixed")
            except (TypeError, ValueError):
                dt = pd.to_datetime(raw, errors="coerce", dayfirst=True)

    if pd.isna(dt):
        return pd.NaT
    dt = pd.Timestamp(dt)
    return dt if 2000 <= dt.year <= 2100 else pd.NaT


def parse_date_time(date_value, time_value=None):
    date_dt = parse_dt(date_value)
    if pd.isna(date_dt) or time_value is None:
        return date_dt
    try:
        if pd.isna(time_value):
            return date_dt
    except (TypeError, ValueError):
        pass

    if date_dt.hour or date_dt.minute or date_dt.second:
        return date_dt

    raw_time = str(time_value).strip()
    if not raw_time or raw_time.lower() in INVALID_TOKENS:
        return date_dt

    try:
        fraction = float(raw_time)
        if 0 <= fraction < 1 and re.fullmatch(r"\d+(?:\.\d+)?", raw_time):
            seconds = round(fraction * 86400)
            hh, rem = divmod(seconds, 3600)
            mm, ss = divmod(rem, 60)
            raw_time = f"{hh % 24:02d}:{mm:02d}:{ss:02d}"
    except ValueError:
        pass

    combined = pd.to_datetime(f"{date_dt.strftime('%Y-%m-%d')} {raw_time}", errors="coerce")
    return combined if not pd.isna(combined) else date_dt


def clean_number(value):
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass

    raw = str(value).strip()
    if not raw or raw.lower() in INVALID_TOKENS:
        return None
    if re.fullmatch(r"\d+\.0", raw):
        raw = raw[:-2]
    if re.fullmatch(r"\d+(?:\.\d+)?[eE][+-]?\d+", raw):
        try:
            raw = format(int(float(raw)), "d")
        except (ValueError, OverflowError):
            return None
    digits = re.sub(r"\D", "", raw)
    if digits.startswith("8801") and len(digits) == 13:
        digits = "0" + digits[3:]
    elif digits.startswith("880") and len(digits) == 13:
        digits = digits[3:]
    if len(digits) == 11 and digits.startswith("01"):
        return digits
    return digits if len(digits) >= 5 else None


def duration_seconds(value):
    if value is None:
        return 0
    try:
        if pd.isna(value):
            return 0
    except (TypeError, ValueError):
        pass

    raw = str(value).strip()
    if not raw or raw.lower() in INVALID_TOKENS:
        return 0
    if ":" in raw:
        parts = raw.split(":")
        try:
            nums = [int(float(x)) for x in parts]
            if len(nums) == 3:
                return max(0, nums[0] * 3600 + nums[1] * 60 + nums[2])
            if len(nums) == 2:
                return max(0, nums[0] * 60 + nums[1])
        except ValueError:
            return 0
    try:
        return max(0, int(float(raw)))
    except (ValueError, OverflowError):
        return 0


def fmt_duration(seconds):
    seconds = int(seconds or 0)
    if seconds < 60:
        return f"{seconds} সে."
    if seconds < 3600:
        return f"{seconds // 60} মি. {seconds % 60} সে."
    return f"{seconds // 3600} ঘ. {(seconds % 3600) // 60} মি."


def safe_scalar(value):
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    if isinstance(value, (pd.Timestamp, datetime)):
        return value.isoformat()
    if hasattr(value, "item"):
        try:
            return value.item()
        except Exception:
            pass
    return str(value)


def valid_text(value):
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    return "" if text.lower() in (INVALID_TOKENS | {"0"}) else text


def process_cdr(contents: bytes, filename: str) -> dict:
    ext = os.path.splitext(filename.lower())[1]
    df = read_uploaded_data(contents, ext)
    if df is None or df.empty:
        raise ValueError("ফাইলে কোনো ডেটা পাওয়া যায়নি।")
    df.columns = [str(c).replace("\ufeff", "").strip() for c in df.columns]
    source_row_count = int(len(df))

    dt_col = find_col(df.columns, [
        "START_DTTIME", "START_DATETIME", "START_DATE_TIME", "CALL_DATETIME",
        "CALL_START_TIME", "DATETIME", "DATE_TIME", "EVENT_TIMESTAMP", "TIMESTAMP",
        "START_TIME", "STARTTIME", "START"
    ])
    date_col = find_col(df.columns, [
        "CALL_DATE", "DATE", "START_DATE", "EVENT_DATE", "TRANSACTION_DATE", "CALLING_DATE"
    ])
    time_col = find_col(df.columns, [
        "CALL_TIME", "TIME_ONLY", "START_CLOCK", "EVENT_CLOCK", "CALLING_TIME", "START_TIME", "STARTTIME", "TIME"
    ])

    full_dates = pd.Series([pd.NaT] * len(df), index=df.index, dtype="datetime64[ns]")
    if dt_col:
        parsed = df[dt_col].map(parse_dt)
        parsed_dt = pd.to_datetime(parsed, errors="coerce")
        if parsed_dt.notna().any():
            full_dates = parsed_dt

    if full_dates.isna().all() and date_col:
        full_dates = pd.to_datetime([
            parse_date_time(d, df[time_col].iloc[i] if time_col else None)
            for i, d in enumerate(df[date_col].tolist())
        ], errors="coerce")

    if full_dates.isna().all():
        sample_cols = ", ".join(map(str, df.columns[:30]))
        raise ValueError("তারিখ/সময় কলাম শনাক্ত করা যায়নি। পাওয়া কলাম: " + sample_cols)

    b_col = find_col(df.columns, [
        "B_PARTY", "BPARTY", "CALLED_NUMBER", "CALLED_PARTY", "DIALED_NUMBER",
        "OTHER_PARTY", "DESTINATION_NUMBER", "MSISDN_B", "CALLED", "TO"
    ])
    if b_col is None:
        b_col = find_col(df.columns, ["DESTINATION", "DIALED", "OTHER_PARTY_NUMBER"])
    a_col = find_col(df.columns, ["A_PARTY", "APARTY", "CALLING_NUMBER", "ORIGINATING_NUMBER"])
    dur_col = find_col(df.columns, ["DURATION_SEC", "CALL_DURATION", "DURATION", "DUR", "TALK_TIME", "HOLDING_TIME"])
    type_col = find_col(df.columns, ["CALL_TYPE", "USAGE_TYPE", "SERVICE_TYPE", "EVENT_TYPE", "TYPE"])
    imsi_col = find_col(df.columns, ["IMSI", "IMSIA", "CALLING_IMSI"])
    imei_col = find_col(df.columns, ["IMEI", "CALLING_IMEI"])
    address_col = find_col(df.columns, [
        "SITE_ADDRESS", "TOWER_ADDRESS", "ADDRESS", "SITE_NAME", "CELL_NAME",
        "LOCATION_DESCRIPTION", "ADDRESS_TEXT"
    ])
    lac_col = find_col(df.columns, ["LAC_START_A", "LACSTARTA", "LAC", "FIRST_LAC", "LAST_LAC", "LOCATION_AREA_CODE"])
    ci_col = find_col(df.columns, ["CI_START_A", "CISTARTA", "CELL_ID", "CELLID", "CI", "CGI", "CELL_IDENTITY"])

    df["Full_DateTime"] = full_dates
    df["Call_Date"] = df["Full_DateTime"].dt.strftime("%Y-%m-%d").fillna("N/A")
    df["Call_Time"] = df["Full_DateTime"].dt.strftime("%H:%M:%S").fillna("N/A")
    df["A_Party"] = df[a_col].map(clean_number) if a_col else None
    df["B_Party"] = df[b_col].map(clean_number) if b_col else None
    df["Duration_Sec"] = df[dur_col].map(duration_seconds) if dur_col else 0
    df["Duration_Formatted"] = df["Duration_Sec"].map(fmt_duration)
    df["Location"] = df[address_col].map(valid_text) if address_col else ""

    def cell_ref(row):
        lac = valid_text(row[lac_col]) if lac_col else ""
        ci = valid_text(row[ci_col]) if ci_col else ""
        parts = []
        if lac:
            parts.append("LAC: " + lac)
        if ci:
            parts.append("Cell ID: " + ci)
        return " | ".join(parts)

    df["Cell_Reference"] = df.apply(cell_ref, axis=1)

    def map_url(address):
        address = valid_text(address)
        if len(address) < 4:
            return ""
        query = address if "bangladesh" in address.lower() else address + ", Bangladesh"
        return "https://www.google.com/maps/search/?api=1&query=" + urllib.parse.quote(query, safe="")

    df["Map_URL"] = df["Location"].map(map_url)

    if type_col:
        type_text = df[type_col].astype(str).str.upper()
        voice_mask = ~type_text.str.contains(r"SMS|TEXT|MMS|PROMO", regex=True, na=False)
        if voice_mask.any():
            df = df.loc[voice_mask].copy()

    valid_df = df[df["B_Party"].notna() & (df["B_Party"] != "")].copy()
    night_df = df[
        df["Full_DateTime"].notna()
        & (df["Full_DateTime"].dt.hour >= 0)
        & (df["Full_DateTime"].dt.hour < 6)
    ].copy()

    top_count = [
        {"number": str(number), "count": int(count)}
        for number, count in valid_df["B_Party"].value_counts().head(5).items()
    ]
    top_duration = [
        {"number": str(number), "duration": fmt_duration(total)}
        for number, total in valid_df.groupby("B_Party")["Duration_Sec"].sum()
        .sort_values(ascending=False).head(5).items()
    ]

    loc_df = df[df["Location"].astype(str).str.len() > 0]
    top_locations = []
    if not loc_df.empty:
        for loc, count in loc_df["Location"].value_counts().head(5).items():
            url = loc_df.loc[loc_df["Location"] == loc, "Map_URL"].iloc[0]
            top_locations.append({"location": str(loc), "count": int(count), "map_url": str(url)})

    def records(frame):
        result = []
        cols = [
            "B_Party", "Call_Date", "Call_Time", "Duration_Formatted",
            "Duration_Sec", "Location", "Cell_Reference", "Map_URL"
        ]
        for _, row in frame.iterrows():
            result.append({col: safe_scalar(row.get(col, "")) for col in cols})
        return result

    imsi_values = [valid_text(v) for v in df[imsi_col].tolist()] if imsi_col else []
    imei_values = [valid_text(v) for v in df[imei_col].tolist()] if imei_col else []

    primary_imsi = next((v for v in imsi_values if v), "")
    primary_imei = next((v for v in imei_values if v), "")
    total_seconds = int(valid_df["Duration_Sec"].sum()) if not valid_df.empty else 0

    return {
        "total_calls": int(len(valid_df)),
        "total_duration_formatted": fmt_duration(total_seconds),
        "primary_imsi": primary_imsi,
        "primary_imei": primary_imei,
        "night_calls_count": int(len(night_df)),
        "top_by_count": top_count,
        "top_by_duration": top_duration,
        "top_locations": top_locations,
        "all_calls_details": records(valid_df),
        "night_calls_details": records(night_df),
        "total_rows": source_row_count,
        "valid_datetime_rows": int(df["Full_DateTime"].notna().sum()),
        "invalid_datetime_rows": int(df["Full_DateTime"].isna().sum())
    }


LOGIN_HTML = """
<!DOCTYPE html>
<html lang="bn">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Login - CDR Investigation Portal</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css" rel="stylesheet">
    <style>
        @import url('https://fonts.googleapis.com/css2?family=Hind+Siliguri:wght@400;500;600;700&family=Noto+Sans+Bengali:wght@400;500;600;700;800&display=swap');
        body { background:linear-gradient(135deg,#dbeafe 0%,#f0fdfa 48%,#ede9fe 100%) !important; font-family:'Noto Sans Bengali','Hind Siliguri',sans-serif !important; height: 100vh; display: flex; align-items: center; justify-content: center; }
        .login-card { background:rgba(255,255,255,.97) !important; color:#172554 !important; border:1px solid #dbeafe !important; box-shadow:0 24px 70px rgba(37,99,235,.18) !important; padding: 40px; border-radius: 20px; width: 100%; max-width: 400px; }
        .login-card h3 { color:#172554 !important; }
        .login-card .text-muted,.login-card .text-secondary { color:#52627a !important; }
        .login-card .form-control { background:#fff !important; color:#172554 !important; border:1px solid #cbd5e1 !important; }
        .login-card .form-control::placeholder { color:#94a3b8 !important; }
        .login-card button { background:linear-gradient(110deg,#2563eb,#7c3aed) !important; box-shadow:0 8px 20px rgba(79,70,229,.22); border: none; }
    </style>
</head>
<body>
    <div class="login-card text-center">
        <div class="mb-3 text-indigo">
            <i class="fa-solid fa-shield-halved fa-3x text-primary"></i>
        </div>
        <h3 class="fw-bold text-dark mb-1">CDR সিকিউর পোর্টাল</h3>
        <p class="text-muted mb-4">লগইন করতে আপনার ইউজারনেম ও পাসওয়ার্ড দিন</p>

        <form action="/login" method="POST">
            <div class="mb-3 text-start">
                <label class="form-label fw-bold text-secondary">ইউজারনেম</label>
                <input type="text" name="username" class="form-control rounded-pill px-3 py-2" required placeholder="ইউজারনেম দিন">
            </div>

            <div class="mb-4 text-start">
                <label class="form-label fw-bold text-secondary">পাসওয়ার্ড</label>
                <div class="position-relative">
                    <input type="password" name="password" id="passwordField" class="form-control rounded-pill px-3 py-2 pe-5" required placeholder="আপনার পাসওয়ার্ড দিন">
                    <span class="position-absolute top-50 end-0 translate-middle-y me-3 text-secondary" id="togglePassword" style="cursor: pointer;">
                        <i class="fa-solid fa-eye" id="eyeIcon"></i>
                    </span>
                </div>
            </div>

            <button type="submit" class="btn btn-primary w-100 py-2 rounded-pill fw-bold shadow-sm">
                <i class="fa-solid fa-right-to-bracket me-1"></i> লগইন করুন
            </button>
        </form>
    </div>

    <script>
        const togglePassword = document.getElementById('togglePassword');
        const passwordField = document.getElementById('passwordField');
        const eyeIcon = document.getElementById('eyeIcon');

        togglePassword.addEventListener('click', function () {
            const type = passwordField.getAttribute('type') === 'password' ? 'text' : 'password';
            passwordField.setAttribute('type', type);
            if (type === 'text') {
                eyeIcon.classList.remove('fa-eye');
                eyeIcon.classList.add('fa-eye-slash');
            } else {
                eyeIcon.classList.remove('fa-eye-slash');
                eyeIcon.classList.add('fa-eye');
            }
        });
    </script>
</body>
</html>
"""

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="bn">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>CDR Investigation Dashboard</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css" rel="stylesheet">
    <style>
        @import url('https://fonts.googleapis.com/css2?family=Hind+Siliguri:wght@400;500;600;700&family=Noto+Sans+Bengali:wght@400;500;600;700;800&display=swap');
        :root { color-scheme:light !important; }
        body { background:linear-gradient(135deg,#f0f7ff 0%,#f8fafc 48%,#f5f3ff 100%) !important; color:#172554 !important; font-family:'Noto Sans Bengali','Hind Siliguri','Segoe UI',sans-serif !important; }
        .hero-header { background:linear-gradient(105deg,#123b82 0%,#075985 48%,#4338ca 100%) !important; border-bottom:3px solid #22d3ee !important; box-shadow:0 10px 28px rgba(30,64,175,.20) !important; padding:22px 0; }
        .header-inner,.brand-area,.header-actions,.profile-pill,.workspace-welcome { display:flex; align-items:center; }
        .header-inner { justify-content:space-between; gap:24px; }
        .brand-area { gap:15px; }
        .brand-mark { width:54px; height:54px; display:grid; place-items:center; position:relative; border-radius:17px; background:linear-gradient(145deg,#2563eb,#06b6d4) !important; color:#fff !important; border:1px solid rgba(255,255,255,.35) !important; font-size:24px; }
        .brand-spark { position:absolute; width:7px; height:7px; border-radius:50%; background:#67e8f9; right:8px; top:8px; box-shadow:0 0 12px #67e8f9; }
        .brand-copy .eyebrow,.section-kicker { color:#dbeafe !important; font-size:.68rem; font-weight:800; letter-spacing:.16em; }
        .status-dot,.chip-dot { display:inline-block; width:7px; height:7px; border-radius:50%; background:#34d399; box-shadow:0 0 10px rgba(52,211,153,.65); margin-right:7px; }
        .brand-copy h2 { margin:3px 0 1px; font-size:clamp(1.45rem,2.2vw,1.95rem) !important; font-weight:800; color:#fff !important; }
        .brand-copy h2 span { background:linear-gradient(90deg,#fff,#a5f3fc) !important; -webkit-background-clip:text; background-clip:text; color:transparent; }
        .brand-copy p { margin:0; color:#dbeafe !important; font-size:1rem !important; }
        .header-actions { gap:14px; }
        .profile-pill { gap:10px; padding:8px 13px 8px 8px; border:1px solid rgba(255,255,255,.22) !important; border-radius:15px; background:rgba(255,255,255,.12) !important; }
        .profile-avatar { width:39px; height:39px; display:grid; place-items:center; border-radius:12px; background:linear-gradient(145deg,#7464e8,#3e8dbd); font-size:.82rem; font-weight:800; color:white; }
        .profile-copy strong { font-size:.85rem; color:#fff !important; display:block; }
        .profile-copy span { margin-top:2px; font-size:.7rem; color:#dbeafe !important; display:block; }
        .logout-btn { color:#fff !important; text-decoration:none; font-size:.82rem; font-weight:700; padding:11px 14px; border:1px solid #ff8794; border-radius:12px; background:#ef233c !important; box-shadow:0 6px 16px rgba(239,35,60,.28); transition:.2s; }
        .logout-btn:hover { background:#c1122f !important; color:#fff !important; transform:translateY(-1px); }
        .workspace-container { max-width:1500px; padding-top:28px; padding-bottom:30px; }
        .workspace-welcome { justify-content:space-between; gap:20px; margin-bottom:22px; }
        .workspace-welcome h1 { font-size:1.9rem !important; font-weight:800; color:#172554 !important; margin:6px 0 4px; }
        .workspace-welcome p { margin:0; color:#52627a !important; font-size:1rem !important; }
        .workspace-chip { display:flex; align-items:center; padding:10px 14px; border:1px solid #bfdbfe; border-radius:99px; background:#fff !important; color:#1d4ed8 !important; font-size:.75rem; font-weight:700; }
        .card,.chat-box-container { border:1px solid #dbeafe !important; border-radius:18px !important; background:#fff !important; box-shadow:0 10px 28px rgba(37,99,235,.08) !important; }
        .card:hover { transform:translateY(-2px); border-color:#93c5fd !important; }
        .upload-box { padding:35px 20px; background:linear-gradient(135deg,#eff6ff 0%,#f5f3ff 52%,#ecfeff 100%) !important; border:2px dashed #60a5fa !important; border-radius:17px; cursor:pointer; text-align:center; }
        .upload-box:hover { background:linear-gradient(135deg,#dbeafe,#ede9fe,#cffafe) !important; border-color:#4f46e5 !important; }
        .upload-box h5 { color:#172554 !important; font-size:1.15rem !important; }
        .upload-box p { color:#52627a !important; font-size:.98rem !important; }
        .stat-card-blue { background:linear-gradient(135deg,#dbeafe,#eff6ff) !important; border:1px solid #93c5fd !important; border-left:5px solid #2563eb !important; padding:19px !important; border-radius:17px !important; }
        .stat-card-green { background:linear-gradient(135deg,#d1fae5,#ecfdf5) !important; border:1px solid #6ee7b7 !important; border-left:5px solid #059669 !important; padding:19px !important; border-radius:17px !important; }
        .stat-card-yellow { background:linear-gradient(135deg,#fef3c7,#fffbeb) !important; border:1px solid #fcd34d !important; border-left:5px solid #d97706 !important; padding:19px !important; border-radius:17px !important; }
        .stat-card-red { background:linear-gradient(135deg,#ffe4e6,#fff1f2) !important; border:1px solid #fda4af !important; border-left:5px solid #e11d48 !important; padding:19px !important; border-radius:17px !important; }
        .stat-card-blue h3 { color:#1d4ed8 !important; font-size:1.55rem; }
        .stat-card-green h3 { color:#047857 !important; font-size:1.55rem; }
        .stat-card-yellow h3 { color:#b45309 !important; font-size:1.55rem; }
        .stat-card-red h3 { color:#be123c !important; font-size:1.55rem; }
        .chat-box-container { padding:23px !important; }
        .chat-messages { min-height:220px; height:280px; background:linear-gradient(180deg,#f8fafc,#eff6ff) !important; border:1px solid #dbeafe !important; border-radius:15px !important; padding:18px; overflow-y:auto; }
        .chat-bubble { padding:13px 16px; border-radius:15px; line-height:1.65; max-width:84%; margin-bottom:12px; }
        .chat-ai { background:#e0f2fe !important; color:#164e63 !important; border:1px solid #bae6fd !important; }
        .chat-user { background:linear-gradient(120deg,#4f46e5,#7c3aed) !important; color:#fff !important; margin-left:auto; text-align:right; }
        .table-custom th { background:linear-gradient(90deg,#1d4ed8,#4338ca) !important; color:#fff !important; border-color:#c7d2fe !important; padding: 12px; font-size: 0.85rem; }
        .table-custom td { color:#24334f !important; border-color:#e2e8f0 !important; padding: 12px; font-size: 0.95rem; }
        .table-custom tr:hover td { background:#eff6ff !important; }
        .form-control,.form-select { background:#fff !important; color:#172554 !important; border:1px solid #cbd5e1 !important; min-height:48px !important; border-radius:10px !important; font-size:1rem !important; }
        .form-label { color:#24334f !important; font-weight:700 !important; }
        .btn-primary { background:linear-gradient(110deg,#2563eb,#7c3aed) !important; border:0 !important; color:#fff !important; }
        .btn-outline-secondary { background:#fff !important; color:#334155 !important; border-color:#cbd5e1 !important; }
        .app-footer { display:flex; align-items:center; justify-content:space-between; gap:16px; margin-top:12px; padding:19px 4px 8px; border-top:1px solid #dbeafe; color:#64748b; font-size:.76rem; }
        .app-footer strong { color:#1d4ed8; font-weight:700; }
        .location-text { color:#334155 !important; font-size: 0.88rem; }
        @media (max-width:768px) { .header-inner,.workspace-welcome { align-items:flex-start; flex-direction:column; } .header-actions { width:100%; justify-content:space-between; } }
    </style>
</head>
<body>
    <header class="hero-header">
        <div class="container header-inner">
            <div class="brand-area">
                <div class="brand-mark"><i class="fa-solid fa-brain"></i><span class="brand-spark"></span></div>
                <div class="brand-copy">
                    <div class="eyebrow"><span class="status-dot"></span> PRIVATE ANALYSIS WORKSPACE</div>
                    <h2>CDR <span>Intelligence</span></h2>
                    <p>Call detail record analysis · Investigation workspace</p>
                </div>
            </div>
            <div class="header-actions">
                <div class="profile-pill">
                    <div class="profile-avatar">NH</div>
                    <div class="profile-copy"><strong>নুর হোসেন</strong><span>বাংলাদেশ পুলিশ সদস্য</span></div>
                </div>
                <a href="/logout" class="logout-btn"><i class="fa-solid fa-arrow-right-from-bracket me-2"></i>লগআউট</a>
            </div>
        </div>
    </header>

    <div class="container workspace-container">
        <div class="workspace-welcome">
            <div><span class="section-kicker">WORKSPACE OVERVIEW</span><h1>বিশ্লেষণ ড্যাশবোর্ড</h1><p>CDR ফাইল আপলোড করুন, রেকর্ড বিশ্লেষণ করুন এবং প্রাসঙ্গিক তথ্য খুঁজুন।</p></div>
            <div class="workspace-chip"><i class="fa-solid fa-lock me-2"></i>লোকাল সেশন <span class="chip-dot"></span></div>
        </div>

        <div class="card p-4 mb-4 shadow-sm">
            <div class="upload-box" onclick="document.getElementById('fileInput').click()">
                <div class="mb-2">
                    <i class="fa-solid fa-cloud-arrow-up fa-3x" style="color: #4f46e5;"></i>
                </div>
                <h5 class="fw-bold text-dark mb-1">CDR এক্সেল / সিএসভি ফাইল আপলোড করুন</h5>
                <p class="text-muted small mb-3">ক্লিক করে আপনার ফরেনসিক CDR ফাইল (.xlsx / .xls / .csv) নির্বাচন করুন</p>
                <input type="file" id="fileInput" accept=".xlsx, .xls, .csv" style="display:none;" onchange="uploadFile()">
                <button type="button" class="btn btn-primary px-4 rounded-pill fw-bold shadow-sm"><i class="fa-solid fa-upload me-1"></i> ফাইল সিলেক্ট করুন</button>
            </div>
            <div id="loading" class="text-center mt-3" style="display:none;">
                <div class="spinner-border text-primary" role="status"></div>
                <p class="mt-2 text-primary fw-bold">ফাইল নিখুঁতভাবে প্রসেস করা হচ্ছে, অনুগ্রহ করে অপেক্ষা করুন...</p>
            </div>
        </div>

        <div id="resultArea" style="display:none;">
            <div class="row g-3 mb-4">
                <div class="col-md-3">
                    <div class="card p-3 stat-card-blue">
                        <small class="text-muted fw-bold text-uppercase" style="font-size: 0.75rem;">মোট ভয়েস কল</small>
                        <h3 id="statTotalCalls" class="fw-bold mb-0 mt-1">0</h3>
                    </div>
                </div>
                <div class="col-md-3">
                    <div class="card p-3 stat-card-green">
                        <small class="text-muted fw-bold text-uppercase" style="font-size: 0.75rem;">মোট কথা বলার সময়</small>
                        <h3 id="statTotalDuration" class="fw-bold mb-0 mt-1">0 মি.</h3>
                    </div>
                </div>
                <div class="col-md-3">
                    <div class="card p-3 stat-card-yellow">
                        <small class="text-muted fw-bold text-uppercase" style="font-size: 0.75rem;">IMSI / IMEI তথ্য</small>
                        <div id="statImsiImei" class="fw-bold mt-1 small text-dark"></div>
                    </div>
                </div>
                <div class="col-md-3">
                    <div class="card p-3 stat-card-red">
                        <small class="text-muted fw-bold text-uppercase" style="font-size: 0.75rem;">নাইট কল (০০:০০ - ০৬:০০)</small>
                        <h3 id="statNightCalls" class="fw-bold mb-0 mt-1">0</h3>
                    </div>
                </div>
            </div>

            <div class="row g-3 mb-4">
                <div class="col-md-4">
                    <div class="card p-3 h-100">
                        <h6 class="fw-bold text-primary mb-3"><i class="fa-solid fa-phone-volume me-1"></i> সর্বোচ্চ কল (Top 5 Count)</h6>
                        <ul id="topCountList" class="list-group list-group-flush small"></ul>
                    </div>
                </div>
                <div class="col-md-4">
                    <div class="card p-3 h-100">
                        <h6 class="fw-bold text-success mb-3"><i class="fa-solid fa-clock me-1"></i> সর্বোচ্চ সময় (Top 5 Duration)</h6>
                        <ul id="topDurationList" class="list-group list-group-flush small"></ul>
                    </div>
                </div>
                <div class="col-md-4">
                    <div class="card p-3 h-100">
                        <h6 class="fw-bold text-danger mb-3"><i class="fa-solid fa-location-dot me-1"></i> প্রধান লোকেশন (Top 5)</h6>
                        <ul id="topLocationList" class="list-group list-group-flush small"></ul>
                    </div>
                </div>
            </div>

            <div class="chat-box-container mb-4">
                <h6 class="fw-bold text-primary mb-3"><i class="fa-solid fa-robot me-1"></i> CDR AI ইনভেস্টিগেশন অ্যাসিস্ট্যান্ট</h6>
                <div id="chatMessages" class="chat-messages mb-3">
                    <div class="chat-bubble chat-ai">নতুন CDR ফাইল সফলভাবে প্রসেস করা হয়েছে! এখন এই ফাইলের ডেটা সম্পর্কে আমাকে যেকোনো প্রশ্ন করতে পারেন।</div>
                </div>
                <div class="input-group">
                    <input type="text" id="chatInput" class="form-control" placeholder="যেমন: রাতের কল কয়টি? বা নির্দিষ্ট নম্বর সম্পর্কে তথ্য দিন..." onkeydown="if(event.key==='Enter') askChat()">
                    <button type="button" class="btn btn-primary px-4 fw-bold" onclick="askChat()"><i class="fa-solid fa-paper-plane me-1"></i> পাঠান</button>
                </div>
            </div>

            <div class="card p-3 mb-4">
                <div class="row g-2 align-items-end">
                    <div class="col-md-4">
                        <label class="form-label small">নম্বর বা লোকেশন খুঁজুন</label>
                        <input type="text" id="searchInput" class="form-control" placeholder="নম্বর বা ঠিকানা লিখুন..." oninput="renderTable()">
                    </div>
                    <div class="col-md-3">
                        <label class="form-label small">ফিল্টার ধরন</label>
                        <select id="filterMode" class="form-select" onchange="renderTable()">
                            <option value="all">সকল ভয়েস কল</option>
                            <option value="night">শুধু নাইট কল (০০:০০ - ০৬:০০)</option>
                        </select>
                    </div>
                    <div class="col-md-2">
                        <button type="button" class="btn btn-outline-secondary w-100" onclick="resetFilters()"><i class="fa-solid fa-rotate-left me-1"></i> রিসেট</button>
                    </div>
                </div>
            </div>

            <div class="card p-3">
                <div class="table-responsive">
                    <table class="table table-bordered table-custom align-middle mb-0">
                        <thead>
                            <tr>
                                <th>#</th>
                                <th>B-Party</th>
                                <th>তারিখ</th>
                                <th>সময়</th>
                                <th>সময়কাল</th>
                                <th>লোকেশন / সেল তথ্য</th>
                            </tr>
                        </thead>
                        <tbody id="callsTableBody"></tbody>
                    </table>
                </div>
            </div>
        </div>

        <footer class="app-footer">
            <div><strong>CDR Intelligence</strong> · Investigation Workspace</div>
            <div>হেল্পলাইন: <strong>{{CONTACT_NUMBER}}</strong></div>
        </footer>
    </div>

    <script>
        let currentCdrData = null;

        async function uploadFile() {
            const input = document.getElementById('fileInput');
            if (!input.files || !input.files.length) return;
            const formData = new FormData();
            formData.append('file', input.files[0]);

            document.getElementById('loading').style.display = 'block';
            try {
                const res = await fetch('/api/upload', { method: 'POST', body: formData });
                const data = await res.json();
                if (!res.ok) {
                    alert(data.detail || data.error || 'ফাইল প্রসেস করতে সমস্যা হয়েছে।');
                    return;
                }
                currentCdrData = data;
                renderDashboard(data);
            } catch (err) {
                alert('নেটওয়ার্ক বা সার্ভার ত্রুটি: ' + err.message);
            } finally {
                document.getElementById('loading').style.display = 'none';
                input.value = '';
            }
        }

        function renderDashboard(data) {
            document.getElementById('resultArea').style.display = 'block';
            document.getElementById('statTotalCalls').textContent = data.total_calls ?? 0;
            document.getElementById('statTotalDuration').textContent = data.total_duration_formatted || '0 সে.';
            document.getElementById('statNightCalls').textContent = data.night_calls_count ?? 0;
            document.getElementById('statImsiImei').innerHTML =
                `<div>IMSI: ${data.primary_imsi || 'N/A'}</div><div>IMEI: ${data.primary_imei || 'N/A'}</div>`;

            document.getElementById('topCountList').innerHTML = (data.top_by_count || [])
                .map(item => `<li class="list-group-item d-flex justify-content-between"><span>${item.number}</span><strong>${item.count} কল</strong></li>`)
                .join('') || '<li class="list-group-item text-muted">তথ্য নেই</li>';

            document.getElementById('topDurationList').innerHTML = (data.top_by_duration || [])
                .map(item => `<li class="list-group-item d-flex justify-content-between"><span>${item.number}</span><strong>${item.duration}</strong></li>`)
                .join('') || '<li class="list-group-item text-muted">তথ্য নেই</li>';

            document.getElementById('topLocationList').innerHTML = (data.top_locations || [])
                .map(item => `<li class="list-group-item d-flex justify-content-between align-items-center"><span class="location-text">${item.location}</span>${item.map_url ? `<a href="${item.map_url}" target="_blank" class="btn btn-sm btn-outline-primary">ম্যাপ</a>` : ''}</li>`)
                .join('') || '<li class="list-group-item text-muted">লোকেশন নেই</li>';

            renderTable();
        }

        function renderTable() {
            if (!currentCdrData) return;
            const mode = document.getElementById('filterMode').value;
            const q = (document.getElementById('searchInput').value || '').trim().toLowerCase();
            let rows = mode === 'night' ? (currentCdrData.night_calls_details || []) : (currentCdrData.all_calls_details || []);
            if (q) {
                rows = rows.filter(r =>
                    String(r.B_Party || '').toLowerCase().includes(q) ||
                    String(r.Location || '').toLowerCase().includes(q) ||
                    String(r.Cell_Reference || '').toLowerCase().includes(q)
                );
            }
            const tbody = document.getElementById('callsTableBody');
            tbody.innerHTML = rows.slice(0, 500).map((r, idx) => {
                const locInfo = [r.Location, r.Cell_Reference].filter(Boolean).join(' · ') || 'N/A';
                const mapBtn = r.Map_URL ? ` <a href="${r.Map_URL}" target="_blank" class="ms-1 small text-primary">[ম্যাপ]</a>` : '';
                return `<tr>
                    <td>${idx + 1}</td>
                    <td class="fw-bold">${r.B_Party || 'N/A'}</td>
                    <td>${r.Call_Date || 'N/A'}</td>
                    <td>${r.Call_Time || 'N/A'}</td>
                    <td>${r.Duration_Formatted || '0 সে.'}</td>
                    <td class="location-text">${locInfo}${mapBtn}</td>
                </tr>`;
            }).join('') || '<tr><td colspan="6" class="text-center text-muted">কোনো রেকর্ড পাওয়া যায়নি</td></tr>';
        }

        function resetFilters() {
            document.getElementById('searchInput').value = '';
            document.getElementById('filterMode').value = 'all';
            renderTable();
        }

        function askChat() {
            if (!currentCdrData) {
                alert('আগে একটি CDR ফাইল আপলোড করুন।');
                return;
            }
            const input = document.getElementById('chatInput');
            const msg = input.value.trim();
            if (!msg) return;
            const box = document.getElementById('chatMessages');
            box.innerHTML += `<div class="chat-bubble chat-user">${msg}</div>`;

            const lower = msg.toLowerCase();
            let reply = `মোট ভয়েস কল: ${currentCdrData.total_calls}, মোট সময়: ${currentCdrData.total_duration_formatted}, নাইট কল: ${currentCdrData.night_calls_count}।`;
            const numMatch = msg.match(/01\d{9}|\d{5,15}/);
            if (numMatch) {
                const target = numMatch[0];
                const matches = (currentCdrData.all_calls_details || []).filter(r => String(r.B_Party || '').includes(target));
                reply = `${target} নম্বরের সাথে ${matches.length}টি কল রেকর্ড পাওয়া গেছে।`;
            } else if (lower.includes('নাইট') || lower.includes('রাত') || lower.includes('night')) {
                reply = `রাত ১২টা থেকে সকাল ৬টার মধ্যে মোট ${currentCdrData.night_calls_count}টি কল পাওয়া গেছে।`;
            }

            box.innerHTML += `<div class="chat-bubble chat-ai">${reply}</div>`;
            box.scrollTop = box.scrollHeight;
            input.value = '';
        }
    </script>
</body>
</html>
"""


@app.get("/health")
def health():
    return {"status": "ok", "service": "CDR Intelligence API"}


@app.get("/", response_class=HTMLResponse)
def dashboard(cdr_session: Optional[str] = Cookie(default=None)):
    if not valid_session(cdr_session):
        return HTMLResponse(content=LOGIN_HTML)
    return HTMLResponse(content=HTML_TEMPLATE.replace("{{CONTACT_NUMBER}}", CONTACT_NUMBER))


@app.post("/login")
def login(username: str = Form(...), password: str = Form(...)):
    user_ok = secrets.compare_digest(username.strip(), ADMIN_USER)
    pass_ok = secrets.compare_digest(password, ADMIN_PASS)
    if not (user_ok and pass_ok):
        return HTMLResponse(
            content="<script>alert('ভুল ইউজারনেম অথবা পাসওয়ার্ড!'); window.location.href='/';</script>",
            status_code=401
        )
    token = SESSION_SERIALIZER.dumps({"authenticated": True, "user": ADMIN_USER})
    response = RedirectResponse(url="/", status_code=303)
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        max_age=8 * 60 * 60,
        httponly=True,
        samesite="lax"
    )
    return response


@app.get("/logout")
def logout():
    response = RedirectResponse(url="/", status_code=303)
    response.delete_cookie(key=SESSION_COOKIE)
    return response


@app.post("/api/upload")
async def api_upload(
    file: UploadFile = File(...),
    cdr_session: Optional[str] = Cookie(default=None)
):
    if not valid_session(cdr_session):
        raise HTTPException(status_code=401, detail="সেশন মেয়াদোত্তীর্ণ হয়েছে। পুনরায় লগইন করুন।")

    filename = file.filename or "upload.csv"
    ext = os.path.splitext(filename.lower())[1]
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail="শুধু .xlsx, .xls অথবা .csv ফাইল আপলোড করা যাবে।")

    contents = await file.read()
    if not contents:
        raise HTTPException(status_code=400, detail="ফাইলটি খালি।")
    if len(contents) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="ফাইলের সাইজ নির্ধারিত সীমা অতিক্রম করেছে।")

    try:
        result = process_cdr(contents, filename)
        return JSONResponse(content=result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail="ফাইল প্রসেস করতে অপ্রত্যাশিত ত্রুটি হয়েছে: " + str(exc)) from exc
