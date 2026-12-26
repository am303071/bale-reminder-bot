import json
import os
from pathlib import Path
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import google.auth
import gspread
import jdatetime
import requests


TZ = ZoneInfo("Asia/Tehran")
BALE_API = "https://tapi.bale.ai/bot{token}/sendMessage"

ALLOWED_MODES = {"preview", "weekly", "daily"}
WEEKDAYS = [
    "شنبه", "یکشنبه", "دوشنبه", "سه‌شنبه",
    "چهارشنبه", "پنجشنبه", "جمعه"
]


class DeliveryError(Exception):
    def __init__(self, message, uncertain=False):
        super().__init__(message)
        self.uncertain = uncertain


def load_config():
    token = os.getenv("BALE_TOKEN", "").strip()
    chat_id = os.getenv("BALE_CHAT_ID", "").strip()
    sheet_id = os.getenv("GOOGLE_SHEET_ID", "").strip()
    request_id = os.getenv("REQUEST_ID", "").strip()
    mode = os.getenv("REPORT_MODE", "daily").strip()

    if not token or not chat_id or not sheet_id:
        raise RuntimeError("Required environment variables are missing.")

    if not 8 <= len(request_id) <= 100:
        raise RuntimeError("Invalid or missing REQUEST_ID.")

    if not re.fullmatch(r"[A-Za-z0-9._:-]{8,100}", request_id):
        raise RuntimeError("REQUEST_ID contains invalid characters.")

    if mode not in ALLOWED_MODES:
        raise RuntimeError("Unsupported REPORT_MODE.")

    return {
        "token": token,
        "chat_id": chat_id,
        "sheet_id": sheet_id,
        "request_id": request_id,
        "mode": mode,
    }


def jalali_date(date):
    return jdatetime.date.fromgregorian(date=date).strftime("%Y/%m/%d")


def load_schedule_data(config):
    credentials, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"]
    )

    client = gspread.authorize(credentials)
    spreadsheet = client.open_by_key(config["sheet_id"])

    sheet_name = (
        "پیش‌نمایش هفتگی"
        if config["mode"] == "preview"
        else "برنامه شیفت ها"
    )

    schedule = spreadsheet.worksheet(sheet_name).get_all_values()
    personnel = spreadsheet.worksheet("پرسنل").get_all_values()

    names = {}

    for original_row in personnel[1:]:
        row = original_row + [""] * max(0, 17 - len(original_row))

        code = row[0].strip()
        if code and row[9].strip() == "فعال":
            names[code] = f"{row[1].strip()} {row[2].strip()}".strip()

    shifts_by_person = defaultdict(list)
    valid_rows = []

    for original_row in schedule[1:]:
        row = original_row + [""] * max(0, 18 - len(original_row))

        if not row[1].strip() or row[7].strip() == "لغو شده":
            continue

        try:
            shift_date = datetime.strptime(
                row[1].strip(), "%Y-%m-%d"
            ).date()
        except ValueError:
            continue

        code = row[2].strip()
        name = names.get(code)

        if not name:
            continue

        shift = {
            "date": shift_date,
            "name": name,
            "start": row[4].strip(),
            "end": row[5].strip(),
        }

        shifts_by_person[code].append(shift)
        valid_rows.append(shift)

    return shifts_by_person, valid_rows


def build_daily_messages(shifts_by_person, today):
    target = today + timedelta(days=1)
    shifts = [
        shift
        for items in shifts_by_person.values()
        for shift in items
        if shift["date"] == target
    ]

    shifts.sort(key=lambda item: item["start"])

    lines = [
        f"📅 برنامه شیفت فردا ({jalali_date(target)})",
        ""
    ]

    if shifts:
        for shift in shifts:
            lines.append(
                f"• {shift['start']} تا {shift['end']} — {shift['name']}"
            )
    else:
        lines.append("شیفت ثبت‌شده‌ای وجود ندارد.")

    return ["\n".join(lines)]


def build_weekly_messages(shifts_by_person, today):
    start_date = today + timedelta(days=1)
    end_date = start_date + timedelta(days=6)

    title = (
        f"برنامه هفتگی "
        f"({jalali_date(start_date)} تا {jalali_date(end_date)})"
    )

    messages = []

    for code, items in shifts_by_person.items():
        person_shifts = [
            shift for shift in items
            if start_date <= shift["date"] <= end_date
        ]

        if not person_shifts:
            continue

        person_shifts.sort(
            key=lambda item: (item["date"], item["start"])
        )

        lines = [
            f"📅 {title}",
            f"👤 {person_shifts[0]['name']}",
            ""
        ]

        for shift in person_shifts:
            lines.append(
                f"• {jalali_date(shift['date'])}: "
                f"{shift['start']} تا {shift['end']}"
            )

        messages.append("\n".join(lines))

    if not messages:
        messages.append(
            f"📅 {title}\n\nبرای این بازه شیفت ثبت‌شده‌ای وجود ندارد."
        )

    return messages


def build_preview_messages(valid_rows):
    rows = sorted(
        valid_rows,
        key=lambda item: (item["date"], item["start"])
    )

    if not rows:
        raise RuntimeError("Weekly preview is empty.")

    start_date = rows[0]["date"]
    end_date = rows[-1]["date"]

    lines = [
        "📋 پیشنهاد برنامه شیفت هفتگی",
        "",
        f"📅 بازه: {jalali_date(start_date)} تا {jalali_date(end_date)}",
        "",
        "━━━━━━━━━━━━━━━━━━"
    ]

    current_date = None

    for shift in rows:
        shift_date = shift["date"]

        if shift_date != current_date:
            current_date = shift_date
            day_name = WEEKDAYS[(shift_date.weekday() + 2) % 7]

            lines.extend([
                "",
                f"🗓 {day_name} | {jalali_date(shift_date)}"
            ])

        lines.append(
            f"• {shift['name']} — {shift['start']} تا {shift['end']}"
        )

    lines.extend([
        "",
        "━━━━━━━━━━━━━━━━━━",
        "",
        "📌 توجه: این برنامه پیشنهادی است و هنوز برنامه نهایی محسوب نمی‌شود.",
        "",
        "لطفاً برنامه را بررسی کنید و تغییرات یا درخواست‌های خود را حداکثر تا پایان روز جمعه اعلام نمایید.",
        "",
        "🌱 با تشکر"
    ])

    return ["\n".join(lines)]


def build_messages(config, shifts_by_person, valid_rows, today):
    if config["mode"] == "daily":
        return build_daily_messages(shifts_by_person, today)

    if config["mode"] == "weekly":
        return build_weekly_messages(shifts_by_person, today)

    if config["mode"] == "preview":
        return build_preview_messages(valid_rows)

    raise RuntimeError("Unsupported report mode.")


def send_message(config, message):
    try:
        response = requests.post(
            BALE_API.format(token=config["token"]),
            json={
                "chat_id": config["chat_id"],
                "text": message
            },
            timeout=30,
        )
        response.raise_for_status()

    except requests.HTTPError as exc:
        raise DeliveryError(
            f"Bale rejected the request with HTTP {exc.response.status_code}.",
            uncertain=False
        ) from exc

    except requests.RequestException as exc:
        raise DeliveryError(
            "Bale delivery outcome is uncertain due to a connection error.",
            uncertain=True
        ) from exc

    try:
        result = response.json()
    except ValueError as exc:
        raise DeliveryError(
            "Bale returned an invalid JSON response.",
            uncertain=True
        ) from exc

    if not isinstance(result, dict):
        raise DeliveryError(
            "Bale returned an invalid response structure.",
            uncertain=True
        )

    if result.get("ok") is not True:
        raise DeliveryError(
            "Bale did not confirm message delivery.",
            uncertain=False
        )

    message_result = result.get("result")

    if not isinstance(message_result, dict):
        raise DeliveryError(
            "Bale success response has no message result.",
            uncertain=True
        )

    return message_result


def save_delivery_report(report):
    report_path = Path("delivery-report.json")

    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )

    print("DELIVERY_REPORT=" + json.dumps(
        report,
        ensure_ascii=False
    ))


def send_messages(config, messages):
    total_messages = len(messages)
    successful_messages = []
    failed_count = 0
    uncertain_count = 0

    if total_messages == 0:
        report = {
            "request_id": config["request_id"],
            "report_mode": config["mode"],
            "status": "failed",
            "total_messages": 0,
            "successful_messages": 0,
            "failed_messages": 0,
            "uncertain_messages": 0,
            "delivered_message_ids": [],
            "error": "No messages were generated.",
            "completed_at": datetime.now(TZ).isoformat(),
        }
        save_delivery_report(report)
        return "failed"

    for index, message in enumerate(messages, start=1):
        try:
            result = send_message(config, message)
            successful_messages.append({
                "message_number": index,
                "message_id": result.get("message_id"),
            })

        except DeliveryError as exc:
            failed_count += 1
            if exc.uncertain:
                uncertain_count += 1
            print(f"Message {index} failed: {exc}", file=sys.stderr)

        except Exception as exc:
            failed_count += 1
            uncertain_count += 1
            print(
                f"Message {index} has an unexpected error: "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr
            )

    success_count = len(successful_messages)

    if success_count == total_messages:
        status = "success"
    elif success_count == 0 and uncertain_count > 0:
        status = "uncertain"
    elif success_count == 0:
        status = "failed"
    else:
        status = "partial"

    report = {
        "request_id": config["request_id"],
        "report_mode": config["mode"],
        "status": status,
        "total_messages": total_messages,
        "successful_messages": success_count,
        "failed_messages": failed_count,
        "uncertain_messages": uncertain_count,
        "delivered_message_ids": successful_messages,
        "completed_at": datetime.now(TZ).isoformat(),
    }

    save_delivery_report(report)
    return status


def main():
    config = None

    try:
        config = load_config()

        today = datetime.now(TZ).date()

        shifts_by_person, valid_rows = load_schedule_data(config)

        messages = build_messages(
            config,
            shifts_by_person,
            valid_rows,
            today
        )

        status = send_messages(config, messages)

        return 0 if status == "success" else 1

    except Exception as exc:
        report = {
            "request_id": config["request_id"] if config else os.getenv("REQUEST_ID", ""),
            "report_mode": config["mode"] if config else os.getenv("REPORT_MODE", ""),
            "status": "failed",
            "total_messages": 0,
            "successful_messages": 0,
            "failed_messages": 0,
            "uncertain_messages": 0,
            "delivered_message_ids": [],
            "error": f"{type(exc).__name__}: {exc}",
            "completed_at": datetime.now(TZ).isoformat(),
        }

        try:
            save_delivery_report(report)
        except Exception as report_error:
            print(
                f"REPORT_SAVE_ERROR={type(report_error).__name__}: {report_error}",
                file=sys.stderr
            )

        print(
            f"WORKFLOW_ERROR={type(exc).__name__}: {exc}",
            file=sys.stderr
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())


