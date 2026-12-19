#!/usr/bin/env python3
"""
Moodle to Notion Sync
Fetches course content (files, links, texts, assignments) from Moodle
and syncs them to a Notion database.

Uses incremental sync: only new items are added, existing ones are kept.
Uses a blacklist: all courses are synced except those in BLOCKED_COURSE_IDS.
New courses are automatically included.
Items with "Ignorieren" checkbox checked are skipped (not re-created).
"""

import os
import re
import json
import time
import requests
import urllib3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

urllib3.disable_warnings()

# === Configuration ===
MOODLE_URL = os.environ.get("MOODLE_URL", "https://166005.logineonrw-lms.de").rstrip("/")
MOODLE_USERNAME = os.environ["MOODLE_USERNAME"]
MOODLE_PASSWORD = os.environ["MOODLE_PASSWORD"]
NOTION_TOKEN = os.environ["NOTION_TOKEN"]
NOTION_DATABASE_ID = os.environ["NOTION_DATABASE_ID"]
NOTION_VERSION = "2026-03-11"
MAX_FILE_SIZE = 5 * 1024 * 1024
RATE_LIMIT_SEC = 0.4
BODY_MAX_CHARS = 2000

# Blacklist of old/irrelevant course IDs. Everything NOT in this set gets synced.
# New courses you get enrolled in will automatically be included.
BLOCKED_COURSE_IDS = {
    "500",   # Hebräischkurs EF 2025
    "370",   # 10 Deutsch (Je)
    "245",   # 9a Deutsch (Sn)
    "326",   # 9a Englisch (Ca)
    "111",   # 10a Latein (Wa)
    "519",   # Gk Chinesisch EPh (Ca)
    "518",   # Gk Sozialwissenschaften EPh (Mü)
    "359",   # alt - 10a Politik (Hg)
    "151",   # GK Geschichte (Si) Eph
    "458",   # 10 Physik (Lp)
    "125",   # 10 Kathol. Religionslehre (Wa)
}

BERLIN = ZoneInfo("Europe/Berlin")

def ts_to_date(ts):
    """Unix-Zeitstempel -> YYYY-MM-DD in deutscher Zeit (None bei 0/leer)."""
    try:
        ts = int(ts or 0)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    return datetime.fromtimestamp(ts, tz=BERLIN).strftime("%Y-%m-%d")

def module_date(module, key):
    """Datum aus module['dates'] (z. B. dataid 'duedate'), wie Moodle es seit 3.11 liefert."""
    for d in module.get("dates", []) or []:
        if d.get("dataid") == key:
            return ts_to_date(d.get("timestamp"))
    return None

def file_date(content):
    return ts_to_date(content.get("timecreated")) or ts_to_date(content.get("timemodified"))

# === Moodle API ===

def get_moodle_token():
    url = MOODLE_URL + "/login/token.php"
    data = {"username": MOODLE_USERNAME, "password": MOODLE_PASSWORD, "service": "moodle_mobile_app"}
    resp = requests.post(url, data=data, timeout=30)
    result = resp.json()
    if "token" not in result:
        err = result.get("error", "Unknown error")
        if result.get("errorcode") == "invalidlogin":
            raise Exception("Moodle login failed: invalid username/password.")
        raise Exception("Moodle login failed: " + err)
    print("Moodle token obtained")
    return result["token"]

def moodle_rest(token, function, **params):
    url = MOODLE_URL + "/webservice/rest/server.php"
    params.update({"wstoken": token, "wsfunction": function, "moodlewsrestformat": "json"})
    resp = requests.get(url, params=params, timeout=30)
    try:
        result = resp.json()
        if isinstance(result, dict) and result.get("exception"):
            raise Exception("Moodle API error: " + result.get("message", str(result)))
        return result
    except json.JSONDecodeError:
        raise Exception("Moodle API returned non-JSON: " + resp.text[:200])

def get_user_id(token):
    info = moodle_rest(token, "core_webservice_get_site_info")
    if "userid" not in info:
        raise Exception("Failed to get user info: " + str(info))
    return info["userid"]

def get_courses(token, user_id):
    courses = moodle_rest(token, "core_enrol_get_users_courses", userid=user_id)
    if isinstance(courses, dict) and "error" in courses:
        raise Exception("Failed to get courses: " + str(courses))
    return courses

def get_course_contents(token, course_id):
    sections = moodle_rest(token, "core_course_get_contents", courseid=course_id)
    if isinstance(sections, dict) and "error" in sections:
        print("  WARNING: " + sections.get("message", "error"))
        return []
    return sections

def get_assignments(token, course_ids):
    params = {}
    for i, cid in enumerate(course_ids):
        params["courseids[" + str(i) + "]"] = cid
    try:
        result = moodle_rest(token, "mod_assign_get_assignments", **params)
        if isinstance(result, dict) and "error" in result:
            return {}
        mapping = {}
        for course in result.get("courses", []):
            for a in course.get("assignments", []):
                cm = a.get("coursemodule")
                if cm:
                    mapping[str(cm)] = {"duedate": a.get("duedate", 0), "intro": a.get("intro", "")}
        return mapping
    except Exception as e:
        print("  WARNING: assignments: " + str(e))
        return {}

def download_moodle_file(token, file_url):
    if "/webservice/pluginfile.php/" in file_url:
        url = file_url
    else:
        url = file_url.replace("/pluginfile.php/", "/webservice/pluginfile.php/")
    if "token=" not in url:
        sep = "&" if "?" in url else "?"
        url = url + sep + "token=" + token
    # Die URL enthält den Moodle-Token: nie ins (öffentliche) Log schreiben.
    resp = requests.get(url, timeout=60, verify=False)
    content_type = resp.headers.get("Content-Type", "application/octet-stream")
    print("    Response: " + str(resp.status_code) + " | Type: " + content_type + " | Size: " + str(len(resp.content)) + " bytes")
    if resp.status_code != 200:
        raise Exception("HTTP " + str(resp.status_code) + ": " + resp.text[:200])
    if "text/html" in content_type:
        raise Exception("Got HTML instead of file (likely login redirect)")
    return resp.content, content_type

# === Notion API ===

def notion_headers():
    return {"Authorization": "Bearer " + NOTION_TOKEN, "Notion-Version": NOTION_VERSION, "Content-Type": "application/json"}

def notion_request(method, url, **kwargs):
    for attempt in range(3):
        resp = requests.request(method, url, headers=notion_headers(), timeout=30, **kwargs)
        if resp.status_code == 429:
            wait = float(resp.headers.get("Retry-After", 1))
            print("  Rate limited, waiting " + str(wait) + "s...")
            time.sleep(wait)
            continue
        return resp
    return resp

def get_data_source_id():
    resp = notion_request("GET", "https://api.notion.com/v1/databases/" + NOTION_DATABASE_ID)
    if resp.status_code != 200:
        raise Exception("Failed to get database info: " + str(resp.status_code) + " " + resp.text[:200])
    data_sources = resp.json().get("data_sources", [])
    if not data_sources:
        raise Exception("No data sources found for database " + NOTION_DATABASE_ID)
    ds_id = data_sources[0]["id"]
    print("Data source ID: " + ds_id)
    return ds_id

def ensure_ignorieren_property(ds_id):
    try:
        resp = notion_request("GET", "https://api.notion.com/v1/data_sources/" + ds_id)
        if resp.status_code == 200 and "Ignorieren" not in resp.json().get("properties", {}):
            print("  Adding 'Ignorieren' property...")
            notion_request("PATCH", "https://api.notion.com/v1/data_sources/" + ds_id, json={"properties": {"Ignorieren": {"checkbox": {}}}})
    except Exception as e:
        print("  WARNING ensure Ignorieren: " + str(e))

def query_existing_pages(data_source_id):
    """Liefert {Moodle ID: {page_id, datum, frist, kurs}} und die Menge der ignorierten IDs."""
    existing = {}
    ignored_ids = set()
    has_more = True
    start_cursor = None
    while has_more:
        body = {"page_size": 100}
        if start_cursor:
            body["start_cursor"] = start_cursor
        resp = notion_request("POST", "https://api.notion.com/v1/data_sources/" + data_source_id + "/query", json=body)
        if resp.status_code != 200:
            print("  WARNING: query failed: " + str(resp.status_code) + " " + resp.text[:200])
            return existing, ignored_ids
        data = resp.json()
        for page in data.get("results", []):
            props = page.get("properties", {})
            mid = None
            for t in props.get("Moodle ID", {}).get("rich_text", []):
                if t.get("plain_text"):
                    mid = t["plain_text"]
                    break
            if not mid:
                continue
            existing[mid] = {
                "page_id": page["id"],
                "datum": (props.get("Datum", {}).get("date") or {}).get("start"),
                "frist": (props.get("Frist", {}).get("date") or {}).get("start"),
                "kurs": (props.get("Kurs", {}).get("select") or {}).get("name"),
            }
            if props.get("Ignorieren", {}).get("checkbox", False):
                ignored_ids.add(mid)
        has_more = data.get("has_more", False)
        start_cursor = data.get("next_cursor")
    return existing, ignored_ids

def backfill_page(existing_entry, kurs, datum, frist, stats):
    """Ergänzt fehlendes Datum/Frist und vereinheitlicht den Kursnamen bei schon vorhandenen Seiten."""
    props = {}
    if datum and not existing_entry.get("datum"):
        props["Datum"] = {"date": {"start": datum}}
    if frist and not existing_entry.get("frist"):
        props["Frist"] = {"date": {"start": frist}}
    if kurs and (existing_entry.get("kurs") or "").strip() != kurs:
        props["Kurs"] = {"select": {"name": kurs}}
    if not props:
        return
    resp = notion_request("PATCH", "https://api.notion.com/v1/pages/" + existing_entry["page_id"], json={"properties": props})
    if resp.status_code == 200:
        stats["updated"] += 1
    else:
        stats["update_failed"] += 1
        print("  WARNING: update page: " + str(resp.status_code) + " " + resp.text[:200])
    time.sleep(RATE_LIMIT_SEC)

def upload_file_to_notion(filename, content, content_type):
    print("    Uploading to Notion (" + str(len(content)) + " bytes, " + content_type + ")")
    resp = notion_request("POST", "https://api.notion.com/v1/file_uploads", json={"mode": "single_part", "filename": filename, "content_type": content_type})
    if resp.status_code != 200:
        print("    WARNING: file upload create failed: " + str(resp.status_code) + " " + resp.text[:200])
        return None
    upload_id = resp.json()["id"]
    print("    File upload created: " + str(upload_id))
    resp = requests.post("https://api.notion.com/v1/file_uploads/" + upload_id + "/send", headers={"Authorization": "Bearer " + NOTION_TOKEN, "Notion-Version": NOTION_VERSION}, files={"file": (filename, content, content_type)}, timeout=60)
    if resp.status_code != 200:
        print("    WARNING: file upload send failed: " + str(resp.status_code) + " " + resp.text[:200])
        return None
    print("    File sent, waiting for processing...")
    for _ in range(10):
        time.sleep(1)
        resp = notion_request("GET", "https://api.notion.com/v1/file_uploads/" + upload_id)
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

def create_notion_page(name, kurs, typ, data_source_id, datum=None, frist=None, file_upload_id=None, url=None, moodle_id=None, content_text=None):
    properties = {"Name": {"title": [{"text": {"content": name[:2000]}}]}, "Kurs": {"select": {"name": kurs}}, "Typ": {"select": {"name": typ}}}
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
    body = {"parent": {"data_source_id": data_source_id}, "properties": properties}
    if content_text:
        body["children"] = [{"object": "block", "type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": content_text[:BODY_MAX_CHARS]}}]}}]
    resp = notion_request("POST", "https://api.notion.com/v1/pages", json=body)
    if resp.status_code != 200:
        print("  WARNING: create page: " + str(resp.status_code) + " " + resp.text[:200])
        return False
    return True

def sanitize_filename(name):
    return re.sub(r'[<>:"/\\|?*]', '_', name)[:200]

def process_module(token, module, course_name, existing, ignored_ids, assignments_map, data_source_id, stats):
    mod_id = str(module.get("id", ""))
    if not mod_id:
        return
    if module.get("visible", 1) == 0:
        return
    moodle_id_base = module.get("modname", "") + "_" + mod_id
    name = module.get("name", "Unbenannt")
    mod_type = module.get("modname", "")
    typ = "Text"
    if mod_type in ("resource", "folder"):
        typ = "Datei"
    elif mod_type == "url":
        typ = "Link"
    elif mod_type == "assign":
        typ = "Aufgabe"
    url = module.get("url", "")
    frist = None
    if mod_type == "assign" and mod_id in assignments_map:
        frist = ts_to_date(assignments_map[mod_id].get("duedate", 0))
    if not frist:
        frist = module_date(module, "duedate")
    contents = module.get("contents", []) or []
    file_dates = [file_date(c) for c in contents if c.get("type") == "file" and file_date(c)]
    datum = (min(file_dates) if file_dates else None) \
        or ts_to_date((module.get("contentsinfo") or {}).get("lastmodified")) \
        or module_date(module, "allowsubmissionsfromdate") \
        or module_date(module, "timeopen")
    content_text = None
    if mod_type == "assign" and mod_id in assignments_map:
        intro = assignments_map[mod_id].get("intro", "")
        if intro:
            content_text = re.sub(r'<[^>]+>', '', intro)[:BODY_MAX_CHARS]
    if not content_text and mod_type in ("page", "text", "label"):
        desc = module.get("description", "")
        if desc:
            content_text = re.sub(r'<[^>]+>', '', desc)[:BODY_MAX_CHARS]
    file_items = []
    for c in contents:
        ctype = c.get("type", "")
        if ctype == "file":
            file_url = c.get("fileurl", "")
            filename = sanitize_filename(c.get("filename", name))
            file_size = c.get("filesize", 0)
            if file_size > MAX_FILE_SIZE:
                print("  SKIP large file (" + str(file_size) + " bytes)")
                continue
            if file_url:
                file_items.append((filename, file_url, file_date(c) or datum))
        elif ctype == "url":
            external_url = c.get("fileurl", "")
            if external_url:
                url = external_url
        elif ctype == "text":
            if not content_text:
                content_text = c.get("content", "")
    if file_items:
        for filename, file_url, f_datum in file_items:
            file_moodle_id = moodle_id_base + "_" + filename
            if file_moodle_id in ignored_ids:
                continue
            if file_moodle_id in existing:
                backfill_page(existing[file_moodle_id], course_name, f_datum, frist, stats)
                continue
            file_upload_id = None
            try:
                file_data, content_type = download_moodle_file(token, file_url)
                file_upload_id = upload_file_to_notion(filename, file_data, content_type)
                if not file_upload_id:
                    print("  WARNING: no attachment for new file")
                time.sleep(RATE_LIMIT_SEC)
            except Exception as e:
                print("  WARNING: download/upload failed: " + str(e)[:200])
            if create_notion_page(name=filename, kurs=course_name, typ="Datei", data_source_id=data_source_id, datum=f_datum, frist=frist, file_upload_id=file_upload_id, moodle_id=file_moodle_id):
                stats["created"] += 1
            time.sleep(RATE_LIMIT_SEC)
    else:
        if moodle_id_base in ignored_ids:
            return
        if moodle_id_base in existing:
            backfill_page(existing[moodle_id_base], course_name, datum, frist, stats)
            return
        if create_notion_page(name=name, kurs=course_name, typ=typ, data_source_id=data_source_id, datum=datum, frist=frist, url=url if url else None, moodle_id=moodle_id_base, content_text=content_text):
            stats["created"] += 1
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
    courses = []
    for c in all_courses:
        cid = str(c.get("id", ""))
        course_name = c.get("fullname", "Course " + cid)
        if cid in BLOCKED_COURSE_IDS:
            print("  - SKIP (blacklisted): " + course_name + " (ID: " + cid + ")")
        else:
            print("  + SYNC: " + course_name + " (ID: " + cid + ")")
            courses.append(c)
    print("Courses to sync: " + str(len(courses)))
    if not courses:
        print("No courses to sync. Exiting.")
        return
    course_ids = [str(c.get("id", "")) for c in courses]
    assignments_map = get_assignments(token, course_ids)
    data_source_id = get_data_source_id()
    ensure_ignorieren_property(data_source_id)
    print("Querying existing Notion pages...")
    existing, ignored_ids = query_existing_pages(data_source_id)
    print("Existing items: " + str(len(existing)) + ", ignored: " + str(len(ignored_ids)))
    stats = {"created": 0, "updated": 0, "update_failed": 0}
    for c in courses:
        cid = str(c.get("id", ""))
        course_name = c.get("fullname", "Course " + cid).strip()
        print("\nProcessing: " + course_name)
        sections = get_course_contents(token, cid)
        for section in sections:
            section_name = section.get("name", "")
            modules = section.get("modules", [])
            print("  Section: " + section_name + " (" + str(len(modules)) + " modules)")
            for module in modules:
                process_module(token, module, course_name, existing, ignored_ids, assignments_map, data_source_id, stats)
    print("\nNeu angelegt: " + str(stats["created"]) + ", ergänzt: " + str(stats["updated"]) + ", Fehler beim Ergänzen: " + str(stats["update_failed"]))
    print("=== Sync complete ===")

if __name__ == "__main__":
    main()
