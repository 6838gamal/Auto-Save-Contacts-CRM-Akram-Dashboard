"""
Mobile API — نقاط النهاية التي يتصل بها تطبيق Android.

- تعمل بجانب لوحة الإدارة في نفس السيرفر (Render).
- تستخدم جدول subscription_codes فقط (لا جدول منفصل).
- تتحقق من X-API-Key في كل طلب (إذا كان MOBILE_API_KEY معرّفاً في البيئة).
- متوافقة تماماً مع تطبيق Android (تعتمد أساساً على user_id و code، وبقية الحقول اختيارية بقيم افتراضية).

المسارات الناتجة (لأن prefix="/api"):
    POST /api/subscription/connect
    POST /api/subscription/activate
    POST /api/subscription/verify
    POST /api/subscription/usage
    POST /api/subscription/review-request
    POST /api/clients/sync
    POST /api/mobile/subscriptions/{code}/use
"""
import os
import uuid as _uuid
from typing import Optional
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy import text

from ..database import get_db
from .. import crud


router = APIRouter(prefix="/api", tags=["Mobile App"])


# ═══════════════════════════════════════════════════════════
#  التحقق من مفتاح API
# ═══════════════════════════════════════════════════════════

MOBILE_API_KEY = os.getenv("MOBILE_API_KEY", "").strip()


def verify_mobile_key(x_api_key: Optional[str] = Header(None)):
    """
    - إذا لم يُعرّف MOBILE_API_KEY في البيئة → يسمح (للتطوير فقط).
    - إذا عُرّف → يجب أن يطابق X-API-Key.
    """
    if not MOBILE_API_KEY:
        return
    if not x_api_key or x_api_key != MOBILE_API_KEY:
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")


# ═══════════════════════════════════════════════════════════
#  Pydantic Models — مرنة لتجنب أخطاء 422
#  (الاعتماد الأساسي على user_id و code وبقية الحقول اختيارية)
# ═══════════════════════════════════════════════════════════

class ConnectRequest(BaseModel):
    user_id: str
    device_id: str = ""
    android_id: str = ""
    install_uuid: str = ""
    public_ip: str = ""
    local_ip: str = ""
    location_info: str = ""
    device_model: str = ""
    os_version: str = ""
    network_type: str = ""
    saved_contacts_count: int = 0
    free_contacts_used: int = 0
    free_contacts_limit: int = 100
    free_tier_exhausted: bool = False
    plan_type: str = "FREE"
    active_code: Optional[str] = None
    app_version: str = "1.0"


class ActivateRequest(BaseModel):
    code: str
    user_id: str
    device_id: str = ""
    android_id: str = ""
    install_uuid: str = ""
    public_ip: str = ""
    local_ip: str = ""
    location_info: str = ""
    device_model: str = ""
    os_version: str = ""
    network_type: str = ""
    saved_contacts_count: int = 0
    app_version: str = "1.0"


class VerifyRequest(BaseModel):
    code: str
    user_id: str
    device_id: str = ""
    android_id: str = ""
    public_ip: str = ""
    local_ip: str = ""
    device_model: str = ""
    saved_contacts_count: int = 0
    used_quota_count: int = 0


class UsageRequest(BaseModel):
    code: str
    user_id: str
    device_id: str = ""
    public_ip: str = ""
    used_contacts: int = 0
    total_contacts: int = 0
    plan_type: str = "SUBSCRIBED"


class ReviewRequest(BaseModel):
    user_id: str
    device_id: str = ""
    requested_code: str = ""
    public_ip: str = ""
    local_ip: str = ""
    device_model: str = ""
    location_info: str = ""
    saved_contacts_count: int = 0
    notes: str = ""


class ClientItem(BaseModel):
    phone: str
    original_phone: str = ""
    name: str = ""
    source: str = ""
    created_at: int = 0
    last_activity: int = 0
    interaction_count: int = 1
    is_synced_to_phone: bool = False
    is_deleted: bool = False


class ClientSyncRequest(BaseModel):
    user_id: str
    device_id: str = ""
    public_ip: str = ""
    plan_type: str = "FREE"
    clients: list[ClientItem] = []


class UsageLogRequest(BaseModel):
    user_id: str
    device_id: str = ""
    ip: Optional[str] = None


# ═══════════════════════════════════════════════════════════
#  دوال مساعدة
# ═══════════════════════════════════════════════════════════

def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(value) -> Optional[datetime]:
    """
    ✨ يحوّل أي تمثيل للوقت إلى datetime بتوقيت UTC بأمان.

    - None              → None
    - int / float       → Unix timestamp (ثواني، أو ميلي ثانية إن > 1e12)
    - str               → ISO 8601 (يدعم اللاحقة 'Z')
    - datetime          → يُعاد كما هو (مع إضافة UTC إن كان naive)
    """
    if value is None:
        return None

    if isinstance(value, bool):
        # bool subclass من int — نرفضه صراحةً
        raise TypeError("Unsupported datetime type: bool")

    if isinstance(value, (int, float)):
        if value > 1e12:          # ميلي ثانية
            value = value / 1000.0
        dt = datetime.fromtimestamp(value, tz=timezone.utc)

    elif isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)

    elif isinstance(value, datetime):
        dt = value

    else:
        raise TypeError(f"Unsupported datetime type: {type(value)}")

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    return dt.astimezone(timezone.utc)


def _dt_to_epoch_ms(dt: Optional[datetime]) -> Optional[int]:
    """يحوّل datetime إلى epoch milliseconds كما يتوقعه تطبيق Android."""
    safe = _ensure_utc(dt)
    if safe is None:
        return None
    try:
        return int(safe.timestamp() * 1000)
    except Exception:
        return None


def _is_row_expired(is_lifetime: bool, expires_at: Optional[datetime], now: Optional[datetime] = None) -> bool:
    if is_lifetime:
        return False
    exp = _ensure_utc(expires_at)
    if exp is None:
        return False
    ref = now or _now_utc()
    return ref >= exp


def _is_dev_code(code: Optional[str]) -> bool:
    return bool(code) and code.strip().upper().startswith("DEV-")


def _fetch_code_row(db: Session, code: str):
    return db.execute(text("""
        SELECT
            code, plan_label, is_subscribed, is_active, is_trial, is_lifetime,
            duration_minutes, max_contacts, used_contacts,
            bound_user_id, bound_ip,
            activated_at, expires_at, notes,
            free_contacts_used, free_contacts_limit, free_tier_exhausted,
            saved_contacts_count, device_id, android_id, install_uuid
        FROM subscription_codes
        WHERE UPPER(code) = :code
        LIMIT 1
    """), {"code": code.strip().upper()}).mappings().first()


def _find_row_by_identity(db: Session, req: ConnectRequest) -> Optional[str]:
    """
    يبحث عن أنسب صف للجهاز بالأولوية التالية (الأهم أولاً):
    1) كود مدفوع/حقيقي (لا يبدأ بـ DEV-) وفعّال ومربوط بهذا user_id أو active_code أو install_uuid.
    2) الكود المرسل صراحةً في active_code (إذا لم يكن DEV-).
    3) أي صف آخر مطابق لـ bound_user_id.
    4) أي صف مطابق لـ install_uuid (غالباً صف DEV- مؤقت).
    """
    active_code = (req.active_code or "").strip().upper()
    uid = (req.user_id or "").strip()
    install_uuid = (req.install_uuid or "").strip()

    row = db.execute(text("""
        SELECT code FROM subscription_codes
        WHERE (
            (UPPER(code) = :active_code AND :active_code != '')
            OR (bound_user_id = :uid AND :uid != '' AND bound_user_id IS NOT NULL)
            OR (install_uuid = :uuid AND :uuid != '' AND install_uuid IS NOT NULL)
        )
        ORDER BY
            CASE
                -- 1) أولوية قصوى لكود حقيقي (غير DEV-) فعّال ومشترك
                WHEN UPPER(code) NOT LIKE 'DEV-%'
                     AND UPPER(code) NOT LIKE 'REV-%'
                     AND COALESCE(is_subscribed, FALSE) = TRUE
                     AND COALESCE(is_active, FALSE) = TRUE
                     AND (bound_user_id = :uid OR UPPER(code) = :active_code OR install_uuid = :uuid)
                     THEN 0
                -- 2) الكود النشط المرسل من التطبيق (إن لم يكن DEV-)
                WHEN :active_code != ''
                     AND UPPER(code) = :active_code
                     AND UPPER(code) NOT LIKE 'DEV-%'
                     THEN 1
                -- 3) صف DEV- لكن الإدارة فعّلته يدوياً
                WHEN UPPER(code) LIKE 'DEV-%'
                     AND COALESCE(is_subscribed, FALSE) = TRUE
                     AND COALESCE(is_active, FALSE) = TRUE
                     AND (expires_at IS NOT NULL OR COALESCE(is_lifetime, FALSE) = TRUE)
                     AND (bound_user_id = :uid OR install_uuid = :uuid)
                     THEN 2
                -- 4) أي صف مربوط بـ user_id
                WHEN :uid != '' AND bound_user_id = :uid THEN 3
                -- 5) صف install_uuid
                ELSE 4
            END,
            updated_at DESC NULLS LAST
        LIMIT 1
    """), {
        "uuid": install_uuid,
        "uid": uid,
        "active_code": active_code,
    }).fetchone()
    return row[0] if row else None


def _build_subscription_payload(row, fallback_message: str = "", default_status: str = "active") -> dict:
    """يبني JSON متوافق 100% مع SubscriptionApiResponse في تطبيق Android."""
    now = _now_utc()
    code = (row["code"] or "").strip().upper()
    is_lifetime = bool(row["is_lifetime"])
    is_subscribed = bool(row["is_subscribed"])
    is_active = bool(row["is_active"])
    expires_dt = _ensure_utc(row["expires_at"])
    activated_dt = _ensure_utc(row["activated_at"])
    expired = _is_row_expired(is_lifetime, expires_dt, now)

    final_active = is_active and is_subscribed and not expired
    is_unpaid_dev = _is_dev_code(code) and not is_lifetime and expires_dt is None and (row["duration_minutes"] or 0) <= 0 and not (row["plan_label"] or "").strip()

    if is_unpaid_dev:
        status = default_status
        valid = True
        final_active = False
        final_subscribed = False
    elif expired:
        status = "expired"
        valid = False
        final_active = False
        final_subscribed = is_subscribed
    elif final_active:
        status = "active"
        valid = True
        final_subscribed = True
    else:
        status = "inactive"
        valid = False
        final_subscribed = is_subscribed

    return {
        "valid": valid,
        "is_subscribed": final_subscribed,
        "is_active": final_active,
        "is_trial": bool(row["is_trial"]),
        "is_lifetime": is_lifetime,
        "status": status,
        "message": fallback_message,
        "code": code,
        "active_code": code if final_active else None,
        "plan_label": row["plan_label"] or "",
        "plan_type": "SUBSCRIBED" if final_active else "FREE",
        "duration_minutes": int(row["duration_minutes"] or 0),
        "max_contacts": row["max_contacts"],
        "used_contacts": int(row["used_contacts"] or 0),
        "bound_user_id": row["bound_user_id"] or "",
        "activated_at": _dt_to_epoch_ms(activated_dt),
        "expires_at": None if is_lifetime else _dt_to_epoch_ms(expires_dt),
        "free_contacts_used": int(row["free_contacts_used"] or 0),
        "free_contacts_limit": int(row["free_contacts_limit"] or 100),
        "free_tier_exhausted": bool(row["free_tier_exhausted"]),
    }


# ═══════════════════════════════════════════════════════════
#  Endpoints
# ═══════════════════════════════════════════════════════════

@router.post("/subscription/connect", dependencies=[Depends(verify_mobile_key)])
def connect(req: ConnectRequest, db: Session = Depends(get_db)):
    """
    عند بدء التطبيق: يسجّل/يُحدّث الجهاز ويعيد حالة الاشتراك الحقيقية.
    - يعطي أولوية قصوى لأي كود مدفوع فعّال قبل صف DEV- المؤقت.
    - إذا لم يوجد صف → يُنشئ صفاً جديداً بكود مؤقت DEV-XXXX (مجاني).
    """
    code = _find_row_by_identity(db, req)

    if code:
        # لا نكتب فوق free_contacts_used بقيمة أصغر، ولا نُفسد is_subscribed / is_active
        db.execute(text("""
            UPDATE subscription_codes SET
                bound_user_id = COALESCE(NULLIF(bound_user_id, ''), :user_id),
                device_id = CASE WHEN :device_id != '' THEN :device_id ELSE device_id END,
                android_id = CASE WHEN :android_id != '' THEN :android_id ELSE android_id END,
                install_uuid = CASE WHEN :install_uuid != '' THEN :install_uuid ELSE install_uuid END,
                public_ip = CASE WHEN :public_ip != '' THEN :public_ip ELSE public_ip END,
                local_ip = CASE WHEN :local_ip != '' THEN :local_ip ELSE local_ip END,
                location_info = CASE WHEN :location_info != '' THEN :location_info ELSE location_info END,
                device_model = CASE WHEN :device_model != '' THEN :device_model ELSE device_model END,
                os_version = CASE WHEN :os_version != '' THEN :os_version ELSE os_version END,
                network_type = CASE WHEN :network_type != '' THEN :network_type ELSE network_type END,
                saved_contacts_count = GREATEST(COALESCE(saved_contacts_count, 0), :saved_contacts_count),
                free_contacts_used = GREATEST(COALESCE(free_contacts_used, 0), :free_contacts_used),
                free_contacts_limit = COALESCE(NULLIF(free_contacts_limit, 0), :free_contacts_limit),
                free_tier_exhausted = COALESCE(free_tier_exhausted, FALSE) OR :free_tier_exhausted,
                app_version = CASE WHEN :app_version != '' THEN :app_version ELSE app_version END,
                last_seen = NOW(),
                updated_at = NOW()
            WHERE UPPER(code) = :code
        """), {**req.model_dump(), "code": code.strip().upper()})
        db.commit()
    else:
        code = f"DEV-{_uuid.uuid4().hex[:12].upper()}"
        db.execute(text("""
            INSERT INTO subscription_codes (
                code, plan_label, is_subscribed, is_active, is_trial, is_lifetime,
                duration_minutes, max_contacts, used_contacts,
                bound_user_id, bound_ip,
                activated_at, expires_at, notes,
                created_at, updated_at, last_seen,
                device_id, android_id, install_uuid,
                public_ip, local_ip, location_info, device_model,
                os_version, network_type, saved_contacts_count,
                free_contacts_used, free_contacts_limit, free_tier_exhausted,
                app_version
            ) VALUES (
                :code, '', FALSE, FALSE, FALSE, FALSE,
                0, NULL, 0,
                :user_id, :public_ip,
                NULL, NULL, 'Auto-created device row',
                NOW(), NOW(), NOW(),
                :device_id, :android_id, :install_uuid,
                :public_ip, :local_ip, :location_info, :device_model,
                :os_version, :network_type, :saved_contacts_count,
                :free_contacts_used, :free_contacts_limit, :free_tier_exhausted,
                :app_version
            )
        """), {**req.model_dump(), "code": code})
        db.commit()

    row = _fetch_code_row(db, code)
    if not row:
        return {
            "valid": True,
            "is_subscribed": False,
            "is_active": False,
            "status": "connected",
            "message": "تم الاتصال بنجاح",
            "code": code,
        }

    # إذا كان صف DEV- غير مشترك، نعيد status="connected" و is_subscribed=False ليعمل الوضع المجاني بوضوح
    payload = _build_subscription_payload(
        row,
        fallback_message="تم الاتصال وتحديث حالة الاشتراك بنجاح",
        default_status="connected",
    )
    if _is_dev_code(row["code"]) and not payload["is_active"]:
        payload["valid"] = True
        payload["status"] = "connected"
    return payload


@router.post("/subscription/activate", dependencies=[Depends(verify_mobile_key)])
def activate(req: ActivateRequest, db: Session = Depends(get_db)):
    """
    تفعيل كود اشتراك وربطه بـ user_id فقط.
    - لا يتطلب رقم جوال أو إيميل.
    - إذا كان الكود مربوطاً بـ user_id آخر → يرفض.
    - يدعم الاشتراكات المحددة بمدة (duration_minutes / expires_at) ومدى الحياة (is_lifetime).
    """
    code = (req.code or "").strip().upper()
    uid = (req.user_id or "").strip()
    if not code:
        return {
            "valid": False,
            "is_subscribed": False,
            "is_active": False,
            "status": "invalid",
            "message": "يرجى إدخال كود الاشتراك أولاً.",
        }

    row = _fetch_code_row(db, code)
    if not row:
        return {
            "valid": False,
            "is_subscribed": False,
            "is_active": False,
            "status": "invalid",
            "message": "كود الاشتراك غير موجود في قاعدة البيانات.",
            "code": code,
        }

    bound_uid = (row["bound_user_id"] or "").strip()
    if bound_uid and bound_uid != uid:
        return {
            "valid": False,
            "is_subscribed": bool(row["is_subscribed"]),
            "is_active": False,
            "status": "rejected",
            "message": "هذا الكود مستخدم مسبقاً على جهاز آخر ولا يمكن استخدامه على هذا الجهاز.",
            "code": code,
            "bound_user_id": bound_uid,
        }

    now = _now_utc()
    is_lifetime = bool(row["is_lifetime"])
    activated_dt = _ensure_utc(row["activated_at"]) or now
    expires_dt = _ensure_utc(row["expires_at"])
    duration_minutes = int(row["duration_minutes"] or 0)

    # حساب تاريخ الانتهاء إذا لم يكن محدداً مسبقاً وكان هناك duration_minutes
    if is_lifetime:
        expires_dt = None
    elif expires_dt is None and duration_minutes > 0:
        expires_dt = activated_dt + timedelta(minutes=duration_minutes)

    if _is_row_expired(is_lifetime, expires_dt, now):
        return {
            "valid": False,
            "is_subscribed": bool(row["is_subscribed"]),
            "is_active": False,
            "status": "expired",
            "message": "انتهت صلاحية كود الاشتراك هذا.",
            "code": code,
            "activated_at": _dt_to_epoch_ms(activated_dt),
            "expires_at": _dt_to_epoch_ms(expires_dt),
        }

    # تفعيل الكود في قاعدة البيانات
    db.execute(text("""
        UPDATE subscription_codes SET
            is_subscribed = TRUE,
            is_active = TRUE,
            bound_user_id = :user_id,
            bound_ip = CASE WHEN :public_ip != '' THEN :public_ip ELSE bound_ip END,
            device_id = CASE WHEN :device_id != '' THEN :device_id ELSE device_id END,
            android_id = CASE WHEN :android_id != '' THEN :android_id ELSE android_id END,
            install_uuid = CASE WHEN :install_uuid != '' THEN :install_uuid ELSE install_uuid END,
            public_ip = CASE WHEN :public_ip != '' THEN :public_ip ELSE public_ip END,
            local_ip = CASE WHEN :local_ip != '' THEN :local_ip ELSE local_ip END,
            location_info = CASE WHEN :location_info != '' THEN :location_info ELSE location_info END,
            device_model = CASE WHEN :device_model != '' THEN :device_model ELSE device_model END,
            os_version = CASE WHEN :os_version != '' THEN :os_version ELSE os_version END,
            network_type = CASE WHEN :network_type != '' THEN :network_type ELSE network_type END,
            saved_contacts_count = GREATEST(COALESCE(saved_contacts_count, 0), :saved_contacts_count),
            app_version = CASE WHEN :app_version != '' THEN :app_version ELSE app_version END,
            activated_at = :activated_at,
            expires_at = :expires_at,
            last_seen = NOW(),
            updated_at = NOW()
        WHERE UPPER(code) = :code
    """), {
        **req.model_dump(),
        "code": code,
        "activated_at": activated_dt,
        "expires_at": expires_dt,
    })

    # تنظيف أي صف DEV- مؤقت سابق لنفس الجهاز حتى لا يتعارض مع الكود المدفوع عند المزامنة
    if not _is_dev_code(code):
        db.execute(text("""
            UPDATE subscription_codes
            SET is_subscribed = FALSE,
                is_active = FALSE,
                updated_at = NOW()
            WHERE UPPER(code) LIKE 'DEV-%'
              AND (
                  (bound_user_id = :uid AND :uid != '')
                  OR (install_uuid = :uuid AND :uuid != '')
              )
        """), {"uid": uid, "uuid": (req.install_uuid or "").strip()})

    db.commit()

    updated = _fetch_code_row(db, code)
    return _build_subscription_payload(
        updated,
        fallback_message="تم تفعيل الاشتراك بنجاح!",
        default_status="active",
    )


@router.post("/subscription/verify", dependencies=[Depends(verify_mobile_key)])
def verify(req: VerifyRequest, db: Session = Depends(get_db)):
    """
    التحقق الدوري من صلاحية كود الاشتراك النشط.
    """
    code = (req.code or "").strip().upper()
    uid = (req.user_id or "").strip()

    row = _fetch_code_row(db, code)
    if not row:
        return {
            "valid": False,
            "is_subscribed": False,
            "is_active": False,
            "status": "invalid",
            "message": "كود الاشتراك غير موجود.",
            "code": code,
        }

    bound_uid = (row["bound_user_id"] or "").strip()
    if bound_uid and uid and bound_uid != uid:
        return {
            "valid": False,
            "is_subscribed": bool(row["is_subscribed"]),
            "is_active": False,
            "status": "rejected",
            "message": "هذا الكود مرتبط بحساب آخر.",
            "code": code,
            "bound_user_id": bound_uid,
        }

    now = _now_utc()
    is_lifetime = bool(row["is_lifetime"])
    expires_dt = _ensure_utc(row["expires_at"])
    expired = _is_row_expired(is_lifetime, expires_dt, now)

    db.execute(text("""
        UPDATE subscription_codes SET
            device_id = CASE WHEN :device_id != '' THEN :device_id ELSE device_id END,
            android_id = CASE WHEN :android_id != '' THEN :android_id ELSE android_id END,
            public_ip = CASE WHEN :public_ip != '' THEN :public_ip ELSE public_ip END,
            local_ip = CASE WHEN :local_ip != '' THEN :local_ip ELSE local_ip END,
            device_model = CASE WHEN :device_model != '' THEN :device_model ELSE device_model END,
            saved_contacts_count = GREATEST(COALESCE(saved_contacts_count, 0), :saved_contacts_count),
            used_contacts = GREATEST(COALESCE(used_contacts, 0), :used_quota_count),
            is_active = CASE WHEN :expired THEN FALSE ELSE is_active END,
            last_seen = NOW(),
            updated_at = NOW()
        WHERE UPPER(code) = :code
    """), {
        **req.model_dump(),
        "code": code,
        "expired": expired,
    })
    db.commit()

    updated = _fetch_code_row(db, code)
    msg = "الاشتراك ساري المفعول" if (updated and updated["is_active"] and updated["is_subscribed"] and not expired) else (
        "انتهت مدة الاشتراك" if expired else "الاشتراك غير مفعل حالياً"
    )
    return _build_subscription_payload(updated, fallback_message=msg, default_status="inactive")


@router.post("/subscription/usage", dependencies=[Depends(verify_mobile_key)])
def usage(req: UsageRequest, db: Session = Depends(get_db)):
    """تحديث عداد الاستخدام وجهات الاتصال المحفوظة."""
    code = (req.code or "").strip().upper()
    row = _fetch_code_row(db, code)
    if not row:
        return {
            "valid": False,
            "ok": False,
            "message": "الكود غير موجود",
            "used_contacts": req.used_contacts,
            "code": code,
        }

    db.execute(text("""
        UPDATE subscription_codes SET
            used_contacts = GREATEST(COALESCE(used_contacts, 0), :used_contacts),
            saved_contacts_count = GREATEST(COALESCE(saved_contacts_count, 0), :total_contacts),
            public_ip = CASE WHEN :public_ip != '' THEN :public_ip ELSE public_ip END,
            device_id = CASE WHEN :device_id != '' THEN :device_id ELSE device_id END,
            last_seen = NOW(),
            updated_at = NOW()
        WHERE UPPER(code) = :code
    """), {**req.model_dump(), "code": code})
    db.commit()

    updated = _fetch_code_row(db, code)
    payload = _build_subscription_payload(updated, fallback_message="تم تحديث الاستخدام بنجاح")
    payload["ok"] = True
    return payload


@router.post("/subscription/review-request", dependencies=[Depends(verify_mobile_key)])
def review_request(req: ReviewRequest, db: Session = Depends(get_db)):
    """تسجيل طلب مراجعة/تفعيل داخل جدول subscription_codes بكود REV-XXXX."""
    rev_code = f"REV-{_uuid.uuid4().hex[:8].upper()}"
    note_text = f"طلب مراجعة | كود مطلوب: {req.requested_code or '-'} | {req.notes or ''}".strip()
    db.execute(text("""
        INSERT INTO subscription_codes (
            code, plan_label, is_subscribed, is_active, is_trial, is_lifetime,
            duration_minutes, max_contacts, used_contacts,
            bound_user_id, bound_ip,
            activated_at, expires_at, notes,
            created_at, updated_at, last_seen,
            device_id, public_ip, local_ip, location_info, device_model,
            saved_contacts_count
        ) VALUES (
            :code, 'طلب مراجعة', FALSE, FALSE, FALSE, FALSE,
            0, NULL, 0,
            :user_id, :public_ip,
            NULL, NULL, :notes,
            NOW(), NOW(), NOW(),
            :device_id, :public_ip, :local_ip, :location_info, :device_model,
            :saved_contacts_count
        )
    """), {
        "code": rev_code,
        "user_id": req.user_id,
        "public_ip": req.public_ip,
        "local_ip": req.local_ip,
        "location_info": req.location_info,
        "device_model": req.device_model,
        "device_id": req.device_id,
        "saved_contacts_count": req.saved_contacts_count,
        "notes": note_text,
    })
    db.commit()
    return {
        "valid": True,
        "ok": True,
        "message": f"تم إرسال طلب المراجعة بنجاح برقم {rev_code}",
        "code": rev_code,
    }


@router.post("/clients/sync", dependencies=[Depends(verify_mobile_key)])
def sync_clients(req: ClientSyncRequest, db: Session = Depends(get_db)):
    """مزامنة جهات الاتصال مع لوحة الإدارة (إن كانت دالة crud متوفرة)."""
    count = len(req.clients or [])
    if hasattr(crud, "sync_clients"):
        try:
            crud.sync_clients(db, req)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Client sync failed: {exc}")
    return {
        "valid": True,
        "ok": True,
        "message": "تمت مزامنة جهات الاتصال بنجاح",
        "count": count,
    }


@router.post("/mobile/subscriptions/{code}/use", dependencies=[Depends(verify_mobile_key)])
def log_subscription_use(code: str, req: UsageLogRequest, db: Session = Depends(get_db)):
    """تسجيل استخدام الكود لاكتشاف التكرار."""
    clean_code = (code or "").strip().upper()
    row = _fetch_code_row(db, clean_code)
    if not row:
        return {
            "ok": False,
            "is_duplicate": False,
            "message": "الكود غير موجود",
        }

    bound_uid = (row["bound_user_id"] or "").strip()
    is_duplicate = bool(bound_uid and req.user_id and bound_uid != req.user_id.strip())

    # إذا كان لديك دالة crud لتسجيل السجل في جدول منفصل يتم استدعاؤها تلقائياً
    if hasattr(crud, "log_subscription_use"):
        try:
            crud.log_subscription_use(db, code=clean_code, user_id=req.user_id, device_id=req.device_id, ip=req.ip)
        except Exception:
            pass

    return {
        "ok": True,
        "is_duplicate": is_duplicate,
        "message": "تم اكتشاف محاولة استخدام الكود على جهاز آخر" if is_duplicate else "تم تسجيل استخدام الكود بنجاح",
    }
