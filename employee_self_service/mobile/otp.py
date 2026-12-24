import hashlib
import hmac
import secrets
from frappe.utils import cint, now_datetime

import frappe
from frappe import _
from frappe.auth import LoginManager

from employee_self_service.mobile.api_utils import (
    gen_response,
    generate_key,
    get_employee_by_user,
    get_ess_settings,
)


OTP_EXPIRY = 300
OTP_RESEND_COOLDOWN = 60
OTP_MAX_ATTEMPTS = 5
OTP_MAX_RESENDS = 3


def get_challenge_key(challenge_id):
    return f"ess_mobile_email_otp:{challenge_id}"

def is_email_otp_enabled():
    settings = get_ess_settings()
    return cint(settings.enable_email_otp)


def get_resend_key(challenge_id):
    return f"ess_mobile_otp_resend:{challenge_id}"


def generate_otp_hash(challenge_id, otp):
    return hashlib.sha256(
        f"{challenge_id}:{otp}".encode()
    ).hexdigest()


def send_otp_email(email, otp):
    frappe.sendmail(
        recipients=[email],
        subject="Your AlphaX ESS Login Verification Code",
        message=f"""
            <p>Hello,</p>

            <p>Your AlphaX ESS login verification code is:</p>

            <h2>{otp}</h2>

            <p>This code expires in 5 minutes.</p>

            <p>If you did not request this code, please ignore this email.</p>
        """,
        delayed=False
    )


def complete_login(user, is_admin):
    login_manager = LoginManager()

    # Create authenticated session only after OTP verification
    login_manager.user = user
    login_manager.post_login()

    if frappe.response.get("message") == "Logged In":
        frappe.response["user"] = user
        frappe.response["key_details"] = generate_key(user)

        if not is_admin:
            emp_data = get_employee_by_user(user)
            frappe.response["employee_id"] = emp_data.get("name")

        frappe.response["user_type"] = (
            "admin" if is_admin else "employee"
        )

    return gen_response(
        200,
        frappe.response.get("message", "Logged In")
    )


@frappe.whitelist(allow_guest=True, methods=["POST"])
def verify_email_otp(challenge_id, otp):
    try:
        if not challenge_id or not otp:
            return gen_response(
                500,
                "Challenge ID and OTP are required."
            )

        cache_key = get_challenge_key(challenge_id)

        # challenge = frappe.cache.get_value(cache_key)
        
        # Check whether Email OTP authentication is enabled
        if not is_email_otp_enabled():
            frappe.cache.delete_value(cache_key)
            frappe.cache.delete_value(get_resend_key(challenge_id))

            return gen_response(
                500,
                "Email OTP authentication is disabled. Please login again."
            )

        challenge = frappe.cache.get_value(cache_key)

        if not challenge:
            return gen_response(
                500,
                "OTP has expired or is invalid. Please login again."
            )

        # Check original OTP expiry
        expires_at = challenge.get("expires_at")

        if not expires_at or now_datetime().timestamp() >= float(expires_at):
            frappe.cache.delete_value(cache_key)

            return gen_response(
                500,
                "OTP has expired. Please login again."
            )

        # Check maximum verification attempts
        attempts = int(challenge.get("attempts", 0))

        if attempts >= OTP_MAX_ATTEMPTS:
            frappe.cache.delete_value(cache_key)

            return gen_response(
                500,
                "Maximum OTP attempts exceeded. Please login again."
            )

        # Validate submitted OTP
        submitted_hash = generate_otp_hash(
            challenge_id,
            str(otp)
        )

        if not hmac.compare_digest(
            submitted_hash,
            challenge.get("otp_hash", "")
        ):

            # Increase failed attempts
            attempts += 1
            challenge["attempts"] = attempts

            if attempts >= OTP_MAX_ATTEMPTS:
                frappe.cache.delete_value(cache_key)

                return gen_response(
                    500,
                    "Maximum OTP attempts exceeded. Please login again."
                )

            # Preserve original expiry
            remaining_seconds = max(
                1,
                int(float(expires_at) - now_datetime().timestamp())
            )

            frappe.cache.set_value(
                cache_key,
                challenge,
                expires_in_sec=remaining_seconds
            )

            remaining = OTP_MAX_ATTEMPTS - attempts

            return gen_response(
                500,
                f"Invalid OTP. You have {remaining} attempts remaining."
            )

        # OTP is correct: retrieve user information
        user = challenge.get("user")
        is_admin = challenge.get("is_admin", False)

        if not user or not frappe.db.exists("User", user):
            return gen_response(
                500,
                "Invalid login challenge. Please login again."
            )

        # Revalidate employee before completing login
        if not is_admin:
            from employee_self_service.mobile.ess import validate_employee
            validate_employee(user)

        # Consume OTP challenge before creating session
        frappe.cache.delete_value(cache_key)
        frappe.cache.delete_value(get_resend_key(challenge_id))

        # Complete authenticated login
        return complete_login(user, is_admin)

    except Exception:
        frappe.log_error(
            title="ESS Mobile OTP Verification Error",
            message=frappe.get_traceback()
        )

        return gen_response(
            500,
            "OTP verification failed. Please try again."
        )

@frappe.whitelist(allow_guest=True, methods=["POST"])
def resend_email_otp(challenge_id):
    try:
        if not challenge_id:
            return gen_response(
                500,
                "Challenge ID is required."
            )

        cache_key = get_challenge_key(challenge_id)

        # Check whether Email OTP authentication is enabled
        if not is_email_otp_enabled():
            frappe.cache.delete_value(cache_key)
            frappe.cache.delete_value(get_resend_key(challenge_id))

            return gen_response(
                500,
                "Email OTP authentication is disabled. Please login again."
            )

        challenge = frappe.cache.get_value(cache_key)

        if not challenge:
            return gen_response(
                500,
                "OTP session has expired. Please login again."
            )

        # Check original OTP expiry
        expires_at = challenge.get("expires_at")

        if not expires_at:
            frappe.cache.delete_value(cache_key)

            return gen_response(
                500,
                "Invalid OTP session. Please login again."
            )

        expires_at = float(expires_at)
        current_time = now_datetime().timestamp()

        if current_time >= expires_at:
            frappe.cache.delete_value(cache_key)
            frappe.cache.delete_value(get_resend_key(challenge_id))

            return gen_response(
                500,
                "OTP has expired. Please login again."
            )

        # Check resend cooldown
        resend_key = get_resend_key(challenge_id)

        if frappe.cache.get_value(resend_key):
            return gen_response(
                500,
                "Please wait before requesting another OTP."
            )

        # Check maximum resend limit
        resend_count = int(challenge.get("resend_count", 0))

        if resend_count >= OTP_MAX_RESENDS:
            return gen_response(
                500,
                "Maximum OTP resend limit reached. Please login again."
            )

        # Validate registered email
        email = challenge.get("email")

        if not email:
            return gen_response(
                500,
                "No registered email address found."
            )

        # Generate a new six-digit OTP
        otp = str(secrets.randbelow(1000000)).zfill(6)

        new_otp_hash = generate_otp_hash(
            challenge_id,
            otp
        )

        # Send the new OTP
        send_otp_email(
            email,
            otp
        )

        # Update challenge without resetting attempts or expiry
        challenge["otp_hash"] = new_otp_hash
        challenge["resend_count"] = resend_count + 1

        remaining_seconds = max(
            1,
            int(float(expires_at) - now_datetime().timestamp())
        )

        frappe.cache.set_value(
            cache_key,
            challenge,
            expires_in_sec=remaining_seconds
        )

        # Start resend cooldown
        frappe.cache.set_value(
            resend_key,
            1,
            expires_in_sec=OTP_RESEND_COOLDOWN
        )

        # Return response in the same format as initial login
        gen_response(200, "OTP sent successfully.")

        frappe.response["otp_required"] = True
        frappe.response["challenge_id"] = challenge_id

        email_parts = email.split("@", 1)

        if len(email_parts) == 2:
            email_name, email_domain = email_parts

            frappe.response["masked_email"] = (
                email_name[:2]
                + "*" * max(1, len(email_name) - 2)
                + "@"
                + email_domain
            )
        else:
            frappe.response["masked_email"] = "your registered email"

        frappe.response["expires_in"] = remaining_seconds
        frappe.response["resend_after"] = OTP_RESEND_COOLDOWN

    except Exception:
        frappe.log_error(
            title="ESS Mobile OTP Resend Error",
            message=frappe.get_traceback()
        )

        return gen_response(
            500,
            "Unable to resend OTP. Please try again."
        )