#!/usr/bin/env python3
"""
Moodle to Notion Sync
Fetches course content (files, links, texts, assignments) from Moodle
and syncs them to a Notion database.

Uses incremental sync: only new items are added, existing ones are kept.
Only syncs courses listed in COURSE_NAMES.
"""

import os
import re
import json
import time
import requests
import urllib3
from datetime import datetime, timezone

urllib3.disable_warnings()

# === Configuration ===
MOODLE_URL = os.environ.get("MOODLE_URL", "https://166005.logineonrw-lms.de").rstrip("/")
MOODLE_USERNAME = os.environ["MOODLE_USERNAME"]
MOODLE_PASSWORD = os.environ["MOODLE_PASSWORD"]
NOTION_TOKEN = os.environ["NOTION_TOKEN"]
NOTION_DATABASE_ID = os.environ["NOTION_DATABASE_ID"]
NOTION_VERSION = "2025-09-03"  # Updated: File Upload API requires newer version
MAX_FILE_SIZE = 5 * 1024 * 1024  # 5MB per file
RATE_LIMIT_SEC = 0.4
BODY_MAX_CHARS = 2000

# Course name overrides (by course ID) - ONLY these courses are synced
COURSE_NAMES = {
    "31": "Gk Philosophie (Sl) Q1",
    "600": "Sowi GK2 (Hs)",
}

# === Moodle API ===

def get_moodle_token():
    """Get a web service token via login/token.php"""
    url = MOODLE_URL + "/login/token.php"
    data = {
        "username": MOODLE_USERNAME,
        "password": MOODLE_PASSWORD,
        "service": "moodle_mobile_app",
    }
    resp = requests.post(url, data=data, timeout=30)
    result = resp.json()
    if "token" not in result:
        err = result.get("error", "Unknown error")
        errcode = result.get("errorcode", "")
        if errcode == "invalidlogin":
            raise Exception("Moodle login failed: invalid username/password. If your school uses SSO (e.g., Office 365), direct login may not work.")
        raise Exception("Moodle login failed: " + err)
    print("Moodle token obtained")
    return result["token"]


def moodle_rest(token, function, **params):
    """Call a Moodle REST API function"""
    url = MOODLE_URL + "/webservice/rest/server.php"
    params.update({
        "wstoken": token,
        "wsfunction": function,
        "moodlewsrestformat": "json",
    })
    resp = requests.get(url, params=params, timeout=30)
    try:
        result = resp.json()
        if isinstance(result, dict) and result.get("exception"):
            raise Exception("Moodle API error: " + result.get("message", str(result)))
        return result
    except json.JSONDecodeError:
        raise Exception("Moodle API returned non-JSON: " + resp.text[:200])


def get_user_id(token):
    """Get current user ID via core_webservice_get_site_info"""
    info = moodle_rest(token, "core_webservice_get_site_info")
    if "userid" not in info:
        raise Exception("Failed to get user info: " + str(info))
    return info["userid"]


def get_courses(token, user_id):
    """Get user's enrolled courses"""
    courses = moodle_rest(token, "core_enrol_get_users_courses", userid=user_id)
    if isinstance(courses, dict) and "error" in courses:
        raise Exception("Failed to get courses: " + str(courses))
    return courses


def get_course_contents(token, course_id):
    """Get course content (sections with modules)"""
    sections = moodle_rest(token, "core_course_get_contents", courseid=course_id)
    if isinstance(sections, dict) and "error" in sections:
        print("  WARNING: " + sections.get("message", "error"))
        return []
    return sections


def get_assignments(token, course_ids):
    """Get assignments with due dates"""
    params = {}
    for i, cid in enumerate(course_ids):
        params["courseids[" + str(i) + "]"] = cid
    try:
        result = moodle_rest(token, "mod_assign_get_assignments", **params)
        if isinstance(result, dict) and "error" in result:
            print("  WARNING: assignments: " + result.get("message", "error"))
            return {}
        mapping = {}
        for course in result.get("courses", []):
            for a in course.get("assignments", []):
                cm = a.get("coursemodule")
                if cm:
                    mapping[str(cm)] = {
                        "duedate": a.get("duedate", 0),
                        "intro": a.get("intro", ""),
                    }
        return mapping
    except Exception as e:
        print("  WARNING: assignments: " + str(e))
        return {}


def download_moodle_file(token, file_url):
    """Download a file from Moodle using the web service token"""
    url = file_url.replace("/pluginfile.php/", "/webservice/pluginfile.php/")
    if "token=" not in url:
        sep = "&" if "?" in url else "?"
        url = url + sep + "token=" + token
    print("    Downloading: " + url[:120] + "...")
    resp = requests.get(url, timeout=60, verify=False)
    content_type = resp.headers.get("Content-Type", "application/octet-stream")
    print("    Response: " + str(resp.status_code) + " | Type: " + content_type + " | Size: " + str(len(resp.content)) + " bytes")
    if resp.status_code != 200:
        raise Exception("HTTP " + str(resp.status_code) + ": " + resp.text[:200])
    if "text/html" in content_type:
        raise Exception("Got HTML instead of file (likely login redirect): " + resp.text[:200])
    return resp.content, content_type


# === Notion API ===

def notion_headers():
    return {
        "Authorization": "Bearer " + NOTION_TOKEN,
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }

def notion_request(method, url, **kwargs):
    """Make a Notion API request with rate-limit retry"""
    for attempt in range(3):
        resp = requests.request(method, url, headers=notion_headers(), timeout=30, **kwargs)
        if resp.status_code == 429:
            wait = float(resp.headers.get("Retry-After", 1))
            print("  Rate limited, waiting " + str(wait) + "s...")
            time.sleep(wait)
            continue
        return resp
    return resp


def query_existing_pages():
    """Query existing Notion pages to get Moodle IDs for deduplication"""
    moodle_ids = set()
    has_more = True
    start_cursor = None
    while has_more:
        body = {"page_size": 100}
        if start_cursor:
            body["start_cursor"] = start_cursor
        resp = notion_request(
            "POST",
            "https://api.notion.com/v1/databases/" + NOTION_DATABASE_ID + "/query",
            json=body,
        )
        data = resp.json()
        for page in data.get("results", []):
            prop = page.get("properties", {}).get("Moodle ID", {})
            for t in prop.get("rich_text", []):
                if t.get("plain_text"):
                    moodle_ids.add(t["plain_text"])
        has_more = data.get("has_more", False)
        start_cursor = data.get("next_cursor")
    return moodle_ids


def upload_file_to_notion(filename, content, content_type):
    """Upload a file to Notion via File Upload API"""
    print("    Uploading to Notion: " + filename + " (" + str(len(content)) + " bytes, " + content_type + ")")

    # Step 1: Create file upload
    resp = notion_request(
        "POST",
        "https://api.notion.com/v1/file_uploads",
        json={
            "mode": "upload",
            "filename": filename,
            "content_type": content_type,
        },
    )
    if resp.status_code != 200:
        print("    WARNING: file upload create failed: " + str(resp.status_code) + " " + resp.text[:200])
        return None
    upload_id = resp.json()["id"]
    print("    File upload created: " + str(upload_id))

    # Step 2: Send file contents (multipart/form-data, no JSON content-type)
    resp = requests.post(
        "https://api.notion.com/v1/file_uploads/" + upload_id + "/send",
        headers={
            "Authorization": "Bearer " + NOTION_TOKEN,
            "Notion-Version": NOTION_VERSION,
        },
        files={"file": (filename, content, content_type)},
        timeout=60,
    )
    if resp.status_code != 200:
        print("    WARNING: file upload send failed: " + str(resp.status_code) + " " + resp.text[:200])
        return None
    print("    File sent, waiting for processing...")

    # Step 3: Poll for upload completion
    for _ in range(10):
        time.sleep(1)
        resp = notion_request(
            "GET",
            "https://api.notion.com/v1/file_uploads/" + upload_id,
        )
        if resp.status_code != 200:
            print("    WARNING: status check failed: " + str(resp.status_code) + " " + resp.text[:200])
            return None
        status = resp.json().get("status")
        print("    Upload status: " + str(status))
        if status == "uploaded":
            return upload_id
        elif status == "failed":
            print("    WARNING: file upload failed")
            return None
    print("    WARNING: file upload timed out")
    return None


def create_notion_page(name, kurs, typ, datum=None, frist=None,
                        file_upload_id=None, url=None, moodle_id=None,
                        content_text=None):
    """Create a page in the Notion database"""
    properties = {
        "Name": {"title": [{"text": {"content": name[:2000]}}]},
        "Kurs": {"select": {"name": kurs}},
        "Typ": {"select": {"name": typ}},
    }
    if moodle_id:
        properties["Moodle ID"] = {"rich_text": [{"text": {"content": moodle_id}}]}
    if datum:
        properties["Datum"] = {"date": {"start": datum}}
    if frist:
        properties["Frist"] = {"date": {"start": frist}}
    if url:
        properties["URL"] = {"url": url}
    if file_upload_id:
        properties["Anhang"] = {"files": [{"type": "file_upload", "file_upload": {"id": file_upload_id}, "name": name[:200]}]}

    body = {"parent": {"database_id": NOTION_DATABASE_ID}, "properties": properties}

    if content_text:
        body["children"] = [
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {
                    "rich_text": [{"type": "text", "text": {"content": content_text[:BODY_MAX_CHARS]}}]
                },
            }
        ]

    resp = notion_request(
        "POST",
        "https://api.notion.com/v1/pages",
        json=body,
    )
    if resp.status_code != 200:
        print("  WARNING: create page: " + str(resp.status_code) + " " + resp.text[:200])
        return False
    return True


# === Sync Logic ===

def sanitize_filename(name):
    """Remove invalid characters from filename"""
    return re.sub(r'[<>:"/\\|?*]', '_', name)[:200]


def process_module(token, module, course_name, existing_ids, assignments_map):
    """Process a single Moodle module and create Notion page(s) if new"""
    mod_id = str(module.get("id", ""))
    if not mod_id:
        return

    moodle_id_base = module.get("modname", "") + "_" + mod_id
    if moodle_id_base in existing_ids:
        return

    name = module.get("name", "Unbenannt")
    mod_type = module.get("modname", "")
    visible = module.get("visible", 1)
    if visible == 0:
        return

    typ = "Text"
    if mod_type in ("resource", "folder"):
        typ = "Datei"
    elif mod_type == "url":
        typ = "Link"
    elif mod_type == "assign":
        typ = "Aufgabe"
    elif mod_type in ("page", "text", "label"):
        typ = "Text"

    url = module.get("url", "")

    frist = None
    if mod_type == "assign" and mod_id in assignments_map:
        due = assignments_map[mod_id].get("duedate", 0)
        if due:
            frist = datetime.fromtimestamp(due, tz=timezone.utc).strftime("%Y-%m-%d")

    added = module.get("added", 0)
    datum = None
    if added:
        datum = datetime.fromtimestamp(int(added), tz=timezone.utc).strftime("%Y-%m-%d")

    content_text = None
    if mod_type == "assign" and mod_id in assignments_map:
        intro = assignments_map[mod_id].get("intro", "")
        if intro:
            content_text = re.sub(r'<[^>]+>', '', intro)[:BODY_MAX_CHARS]
    if not content_text and mod_type in ("page", "text", "label"):
        desc = module.get("description", "")
        if desc:
            content_text = re.sub(r'<[^>]+>', '', desc)[:BODY_MAX_CHARS]

    contents = module.get("contents", [])
    file_items = []
    if contents:
        for c in contents:
            ctype = c.get("type", "")
            if ctype == "file":
                file_url = c.get("fileurl", "")
                filename = sanitize_filename(c.get("filename", name))
                file_size = c.get("filesize", 0)
                if file_size > MAX_FILE_SIZE:
                    print("  SKIP large file: " + filename + " (" + str(file_size) + " bytes)")
                    continue
                if file_url:
                    file_items.append((filename, file_url))
            elif ctype == "url":
                if not url:
                    url = c.get("fileurl", "")
            elif ctype == "text":
                if not content_text:
                    content_text = c.get("content", "")

    if file_items:
        for filename, file_url in file_items:
            file_moodle_id = moodle_id_base + "_" + filename
            if file_moodle_id in existing_ids:
                continue
            file_upload_id = None
            try:
                file_data, content_type = download_moodle_file(token, file_url)
                file_upload_id = upload_file_to_notion(filename, file_data, content_type)
                if file_upload_id:
                    print("  + Anhang uploaded: " + filename)
                else:
                    print("  WARNING: no attachment for: " + filename)
                time.sleep(RATE_LIMIT_SEC)
            except Exception as e:
                print("  WARNING: download/upload " + filename + ": " + str(e))
            success = create_notion_page(
                name=filename,
                kurs=course_name,
                typ="Datei",
                datum=datum,
                frist=frist,
                file_upload_id=file_upload_id,
                url=None,
                moodle_id=file_moodle_id,
                content_text=None,
            )
            if success:
                print("  + Datei: " + filename + (" [mit Anhang]" if file_upload_id else " [ohne Anhang]"))
            time.sleep(RATE_LIMIT_SEC)
    else:
        success = create_notion_page(
            name=name,
            kurs=course_name,
            typ=typ,
            datum=datum,
            frist=frist,
            file_upload_id=None,
            url=url if url else None,
            moodle_id=moodle_id_base,
            content_text=content_text,
        )
        if success:
            print("  + " + typ + ": " + name)
        time.sleep(RATE_LIMIT_SEC)


def main():
    print("=== Moodle to Notion Sync ===")
    print("Time: " + datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    print("Notion API version: " + NOTION_VERSION)

    token = get_moodle_token()
    user_id = get_user_id(token)
    print("User ID: " + str(user_id))

    all_courses = get_courses(token, user_id)
    print("Total enrolled courses: " + str(len(all_courses)))

    # FILTER: Only sync courses listed in COURSE_NAMES
    courses = []
    for c in all_courses:
        cid = str(c.get("id", ""))
        if cid in COURSE_NAMES:
            print("  + SYNC: " + COURSE_NAMES[cid] + " (ID: " + cid + ")")
            courses.append(c)
        else:
            print("  - SKIP: " + c.get("fullname", "Course " + cid) + " (ID: " + cid + ")")

    print("Courses to sync: " + str(len(courses)))
    if not courses:
        print("No configured courses found. Exiting.")
        return

    course_ids = [str(c.get("id", "")) for c in courses]
    assignments_map = get_assignments(token, course_ids)

    print("Querying existing Notion pages...")
    existing_ids = query_existing_pages()
    print("Existing items: " + str(len(existing_ids)))

    for c in courses:
        cid = str(c.get("id", ""))
        course_name = COURSE_NAMES.get(cid, c.get("fullname", "Course " + cid))
        print("\nProcessing: " + course_name)

        sections = get_course_contents(token, cid)
        for section in sections:
            section_name = section.get("name", "")
            modules = section.get("modules", [])
            print("  Section: " + section_name + " (" + str(len(modules)) + " modules)")
            for module in modules:
                process_module(token, module, course_name, existing_ids, assignments_map)

    print("\n=== Sync complete ===")


if __name__ == "__main__":
    main()