# routers/database.py
"""
استيراد/تصدير قاعدة البيانات الكاملة (subscription_codes + contacts)
مع منع تكرار معرفات الأجهزة (install_uuid / bound_user_id).

المسارات:
  GET  /api/database/export          → تصدير (json | csv | xlsx)
  GET  /api/database/export/preview  → معاينة سريعة
  POST /api/database/import          → استيراد (JSON body)
  POST /api/database/import/csv      → استيراد من CSV نصي
"""
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from pydantic import BaseModel
from typing import List
import io
import csv
import json
import re
from datetime import datetime

from ..database import get_db

router = APIRouter(prefix="/api/database", tags=["database"])


# ═══════════════════════════════════════════════════════════
#  نماذج الطلب
# ═══════════════════════════════════════════════════════════

class ImportPayload(BaseModel):
    subscriptions: List[dict] = []
    contacts: List[dict] = []


# ═══════════════════════════════════════════════════════════
#  أعمدة التصدير (مطابقة لمخطط قاعدة البيانات)
# ═══════════════════════════════════════════════════════════

_SUBSCRIPTION_DB_COLUMNS = [
    "code", "plan_label", "is_subscribed", "is_active", "is_trial",
    "is_lifetime", "duration_minutes", "expires_at", "created_at",
    "bound_user_id", "bound_ip", "user_fullname", "notes",
    "device_id", "android_id", "install_uuid", "public_ip", "local_ip",
    "location_info", "device_model", "os_version", "network_type",
    "saved_contacts_count", "free_contacts_used", "free_contacts_limit",
    "free_tier_exhausted", "app_version", "first_seen", "last_seen",
]

_CONTACT_DB_COLUMNS = [
    "device_id", "name", "phone", "email", "notes", "extra_json", "saved_at",
]


# ═══════════════════════════════════════════════════════════
#  مساعدات
# ═══════════════════════════════════════════════════════════

def _serialize_row(row: dict) -> dict:
    """يحوّل قيم datetime إلى ISO strings ليكون JSON آمناً."""
    out = {}
    for k, v in row.items():
        if isinstance(v, datetime) or hasattr(v, "isoformat"):
            out[k] = v.isoformat()
        else:
            out[k] = v
    return out


def _fetch_all_subscriptions(db: Session) -> list:
    """جلب كل الاشتراكات كقواميس."""
    rows = db.execute(
        text(f"SELECT {', '.join(_SUBSCRIPTION_DB_COLUMNS)} FROM subscription_codes")
    ).mappings().all()
    return [_serialize_row(dict(r)) for r in rows]


def _fetch_all_contacts(db: Session) -> list:
    """جلب كل جهات الاتصال (مع تجاهل الخطأ إن لم يوجد الجدول)."""
    try:
        rows = db.execute(
            text(f"SELECT {', '.join(_CONTACT_DB_COLUMNS)} FROM contacts")
        ).mappings().all()
        return [_serialize_row(dict(r)) for r in rows]
    except SQLAlchemyError:
        return []


# ═══════════════════════════════════════════════════════════
#  التصدير
# ═══════════════════════════════════════════════════════════

@router.get("/export")
def export_database(
    format: str = Query("json", regex="^(json|csv|xlsx)$"),
    contacts: bool = Query(True, description="تضمين جهات الاتصال في JSON"),
    db: Session = Depends(get_db),
):
    """
    يصدّر قاعدة البيانات الكاملة.
      - json : subscriptions + contacts (كامل)
      - csv  : subscriptions فقط (للـ Excel)
      - xlsx : subscriptions فقط (للـ Excel)
    """
    subs = _fetch_all_subscriptions(db)
    contacts_data = _fetch_all_contacts(db) if contacts else []

    # ─── JSON ───
    if format == "json":
        payload = {
            "exported_at": datetime.utcnow().isoformat(),
            "schema_version": 2,
            "counts": {
                "subscriptions": len(subs),
                "contacts": len(contacts_data),
            },
            "subscriptions": subs,
            "contacts": contacts_data,
        }
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        return StreamingResponse(
            io.BytesIO(data),
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="subscriptions_db.json"'},
        )

    # ─── CSV ───
    if format == "csv":
        buf = io.StringIO()
        buf.write("\uFEFF")  # BOM لدعم العربية في Excel
        writer = csv.DictWriter(
            buf,
            fieldnames=_SUBSCRIPTION_DB_COLUMNS,
            extrasaction="ignore",
        )
        writer.writeheader()
        for s in subs:
            writer.writerow(s)
        buf.seek(0)
        return StreamingResponse(
            iter([buf.getvalue()]),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="subscriptions_db.csv"'},
        )

    # ─── XLSX ───
    try:
        from openpyxl import Workbook
    except ImportError:
        raise HTTPException(
            status_code=500,
            detail="openpyxl غير مثبّت. نفّذ: pip install openpyxl",
        )

    wb = Workbook()
    ws = wb.active
    ws.title = "Subscriptions"
    ws.append(_SUBSCRIPTION_DB_COLUMNS)
    for s in subs:
        ws.append([s.get(c, "") for c in _SUBSCRIPTION_DB_COLUMNS])
    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    return StreamingResponse(
        out,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="subscriptions_db.xlsx"'},
    )


@router.get("/export/preview")
def export_preview(db: Session = Depends(get_db)):
    """معاينة سريعة قبل التصدير (عدد السجلات)."""
    subs = _fetch_all_subscriptions(db)
    contacts_data = _fetch_all_contacts(db)
    return {
        "exported_at": datetime.utcnow().isoformat(),
        "subscriptions": len(subs),
        "contacts": len(contacts_data),
    }


# ═══════════════════════════════════════════════════════════
#  الاستيراد (مع منع تكرار الأجهزة)
# ═══════════════════════════════════════════════════════════

def _do_import(db: Session, subs_in: list, contacts_in: list) -> dict:
    """
    المنطق المشترك للاستيراد (يُستخدم من /import و /import/csv).
    يضمن الذرّية عبر db.commit() / db.rollback().
    """
    inserted = skipped_code = skipped_device = 0
    inserted_codes = []

    try:
        # ─── 1) اقرأ البيانات الموجودة ───
        existing = db.execute(text("""
            SELECT code, install_uuid, bound_user_id
            FROM subscription_codes
        """)).mappings().all()

        existing_codes = {str(r["code"]).upper() for r in existing if r["code"]}
        existing_uuids = {
            str(r["install_uuid"]).strip()
            for r in existing if r.get("install_uuid")
        }
        existing_uids = {
            str(r["bound_user_id"]).strip()
            for r in existing if r.get("bound_user_id")
        }

        # ─── 2) استيراد الاشتراكات ───
        for item in subs_in:
            code = str(item.get("code") or "").strip().upper()
            if not code:
                continue

            # (أ) تكرار الكود
            if code in existing_codes:
                skipped_code += 1
                continue

            iu = item.get("install_uuid")
            iu = str(iu).strip() if iu else None

            uid = item.get("bound_user_id")
            uid = str(uid).strip() if uid else None

            # (ب) تكرار معرف الجهاز
            if iu and iu in existing_uuids:
                skipped_device += 1
                continue

            if (not iu) and uid and uid in existing_uids:
                skipped_device += 1
                continue

            # (ج) بناء الصف — فقط الأعمدة المعروفة
            row = {col: item.get(col) for col in _SUBSCRIPTION_DB_COLUMNS}
            row["code"] = code

            cols = list(row.keys())
            placeholders = ", ".join(f":{c}" for c in cols)
            sql = text(
                f"INSERT INTO subscription_codes ({', '.join(cols)}) "
                f"VALUES ({placeholders})"
            )
            db.execute(sql, row)

            # تحديث المجموعات فوراً (لمنع التكرار داخل نفس الملف)
            existing_codes.add(code)
            if iu:
                existing_uuids.add(iu)
            if uid:
                existing_uids.add(uid)

            inserted_codes.append(code)
            inserted += 1

        # ─── 3) استيراد جهات الاتصال ───
        if contacts_in:
            known_devices = {
                str(r[0]).strip()
                for r in db.execute(text(
                    "SELECT DISTINCT install_uuid FROM subscription_codes "
                    "WHERE install_uuid IS NOT NULL"
                )).all()
            } | {
                str(r[0]).strip()
                for r in db.execute(text(
                    "SELECT DISTINCT device_id FROM subscription_codes "
                    "WHERE device_id IS NOT NULL AND device_id <> ''"
                )).all()
            }

            existing_contact_devices = {
                str(r[0]).strip()
                for r in db.execute(text(
                    "SELECT DISTINCT device_id FROM contacts"
                )).all()
            }

            for c in contacts_in:
                dev = str(c.get("device_id") or "").strip()
                if not dev:
                    continue
                if dev not in known_devices:
                    continue
                if dev in existing_contact_devices:
                    continue

                crow = {k: c.get(k) for k in _CONTACT_DB_COLUMNS}
                db.execute(
                    text(f"""
                        INSERT INTO contacts ({', '.join(_CONTACT_DB_COLUMNS)})
                        VALUES ({', '.join(f':{k}' for k in _CONTACT_DB_COLUMNS)})
                    """),
                    crow,
                )
                existing_contact_devices.add(dev)

        db.commit()

    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail=f"فشل الاستيراد: {str(e)}",
        )

    return {
        "inserted": inserted,
        "skipped_code": skipped_code,
        "skipped_device": skipped_device,
        "total_in_file": len(subs_in),
        "contacts_in_file": len(contacts_in),
        "inserted_codes": inserted_codes,
    }


@router.post("/import")
def import_database(payload: ImportPayload, db: Session = Depends(get_db)):
    """
    يستورد قاعدة البيانات مع منع تكرار معرفات الأجهزة.

    قواعد المنع:
      - code موجود مسبقاً                              → skipped_code
      - install_uuid مرتبط بكود آخر                    → skipped_device
      - install_uuid مكرر داخل نفس الملف               → skipped_device
      - bound_user_id مرتبط بكود آخر (بدون install_uuid) → skipped_device
      - جهة اتصال لجهاز غير موجود                       → تُتجاهل
      - جهة اتصال لجهاز لديه جهات مسبقاً                → تُتجاهل
    """
    return _do_import(
        db,
        payload.subscriptions or [],
        payload.contacts or [],
    )


# ═══════════════════════════════════════════════════════════
#  استيراد من CSV نصي (اختياري)
# ═══════════════════════════════════════════════════════════

@router.post("/import/csv")
def import_database_csv(payload: dict, db: Session = Depends(get_db)):
    """
    استيراد من CSV مُحوَّل مسبقاً إلى JSON.
    Body: {"csv_text": "code,bound_user_id,...\nXXXX-YYYY-ZZZZ,user1,..."}
    """
    csv_text = (payload.get("csv_text") or "").strip()
    if not csv_text:
        raise HTTPException(status_code=400, detail="csv_text مطلوب")

    # إزالة BOM إن وُجد
    if csv_text.startswith("\ufeff"):
        csv_text = csv_text[1:]

    lines = re.split(r"\r?\n", csv_text)
    lines = [ln for ln in lines if ln.strip()]
    if len(lines) < 2:
        raise HTTPException(status_code=400, detail="CSV فارغ أو لا يحتوي على صفوف")

    headers = [h.strip() for h in lines[0].split(",")]
    subs = []
    for line in lines[1:]:
        vals = line.split(",")
        obj = {
            headers[i]: (vals[i].strip() if i < len(vals) else "")
            for i in range(len(headers))
        }
        subs.append(obj)

    return _do_import(db, subs, [])
