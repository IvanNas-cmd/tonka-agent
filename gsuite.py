"""
Google Workspace tools (Drive, Docs, Sheets, Forms) via personal OAuth credentials.
"""

import io
import json
import os
import re
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.environ.get("GOOGLE_TOKEN_FILE", os.path.join(BASE_DIR, "google_token.json"))
CREDS_FILE = os.environ.get("GOOGLE_CREDS_FILE", os.path.join(BASE_DIR, "google_credentials.json"))

SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/documents",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/forms.body",
    "https://www.googleapis.com/auth/forms.responses.readonly",
    "https://www.googleapis.com/auth/calendar",
]

EXPORT_MAP = {
    "application/vnd.google-apps.document": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".docx",
    ),
    "application/vnd.google-apps.spreadsheet": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xlsx",
    ),
    "application/vnd.google-apps.presentation": ("application/pdf", ".pdf"),
}


def _extract_id(val: str) -> str:
    s = (val or "").strip()
    m = re.search(r"/(?:d|folders|file/d)/([a-zA-Z0-9_-]{10,})", s)
    if m:
        return m.group(1)
    m2 = re.search(r"[?&]id=([a-zA-Z0-9_-]{10,})", s)
    return m2.group(1) if m2 else s


def _get_creds() -> Credentials:
    if not os.path.exists(TOKEN_FILE):
        raise RuntimeError(
            f"Google OAuth не авторизован ({TOKEN_FILE} не найден). "
            "Нужны google_credentials.json и одноразовая авторизация через auth_google.py."
        )
    creds = Credentials.from_authorized_user_file(TOKEN_FILE)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        with open(TOKEN_FILE, "w", encoding="utf-8") as f:
            f.write(creds.to_json())
        os.chmod(TOKEN_FILE, 0o600)
    if not creds.valid:
        raise RuntimeError("Google OAuth токен недействителен — нужно переавторизоваться через /gauth (или auth_google.py).")
    return creds


_OAUTH_FLOWS: dict[int, object] = {}


def extract_oauth_code(raw_input: str) -> str:
    """Extract OAuth authorization code from either a full redirect URL or raw code string."""
    s = (raw_input or "").strip()
    if not s:
        return ""
    if "code=" in s:
        qs_part = urlsplit(s).query if "://" in s else s.lstrip("?")
        codes = parse_qs(qs_part).get("code") or []
        if codes:
            return codes[0].strip()
        m = re.search(r"[?&]code=([^&\s]+)", s)
        if m:
            return m.group(1).strip()
    return s.split()[0].strip()


def start_remote_oauth(chat_id: int = 0) -> tuple[str | None, str]:
    """Generate a Google OAuth consent URL for remote Telegram re-authorization (/gauth)."""
    if not os.path.exists(CREDS_FILE):
        return None, f"Не найден файл {CREDS_FILE}."
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(
        CREDS_FILE,
        SCOPES,
        redirect_uri="http://127.0.0.1:8765/",
    )
    auth_url, _ = flow.authorization_url(
        access_type="offline",
        prompt="consent",
        include_granted_scopes="true",
    )
    _OAUTH_FLOWS[int(chat_id)] = flow
    return auth_url, ""


def finish_remote_oauth(chat_id: int, code_or_url: str) -> str:
    """Exchange a pasted redirect URL or authorization code for google_token.json."""
    code = extract_oauth_code(code_or_url)
    if not code:
        return "Не нашёл код авторизации. Пришли целиком адрес из строки браузера (`http://127.0.0.1:8765/?code=...`) или сам `code`."
    flow = _OAUTH_FLOWS.get(int(chat_id))
    if flow is None:
        return "Сессия авторизации устарела (или бот перезапускался). Вызови `/gauth` ещё раз."

    os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
    try:
        flow.fetch_token(code=code)
        creds = flow.credentials
        with open(TOKEN_FILE, "w", encoding="utf-8") as f:
            f.write(creds.to_json())
        os.chmod(TOKEN_FILE, 0o600)
        _OAUTH_FLOWS.pop(int(chat_id), None)
        return "Google OAuth обновлён и сохранён! Календарь, Диск, Доки и Таблицы снова работают."
    except Exception as e:
        return f"Ошибка обмена кода на токен: {e}"


def _svc(api: str, version: str):
    creds = _get_creds()
    return build(api, version, credentials=creds, cache_discovery=False)


def gdrive(
    action: str,
    query: str = "",
    file_id: str = "",
    name: str = "",
    folder_id: str = "",
    email: str = "",
    role: str = "reader",
    anyone: bool = False,
    local_path: str = "",
) -> str:
    """Manage Google Drive files and folders."""
    try:
        svc = _svc("drive", "v3")
        fid = _extract_id(file_id)
        parent = _extract_id(folder_id)

        if action in ("list", "search"):
            parts = ["trashed = false"]
            if parent:
                parts.append(f"'{parent}' in parents")
            if query.strip():
                q_raw = query.strip()
                if any(op in q_raw for op in ("=", " contains ", " in ")):
                    parts.append(f"({q_raw})")
                else:
                    esc = q_raw.replace("'", "\\'")
                    parts.append(f"name contains '{esc}'")
            res = svc.files().list(
                q=" and ".join(parts),
                pageSize=25,
                orderBy="modifiedTime desc",
                fields="files(id,name,mimeType,modifiedTime,webViewLink)",
            ).execute()
            files = res.get("files", [])
            if not files:
                return "Ничего не найдено на Google Диске."
            return "\n".join(
                f"- {f['name']} | id={f['id']} | {f['mimeType'].split('.')[-1]} | {f.get('webViewLink', '')}"
                for f in files
            )

        if action == "info":
            f = svc.files().get(
                fileId=fid,
                fields="id,name,mimeType,size,modifiedTime,parents,webViewLink,permissions(id,type,role,emailAddress)",
            ).execute()
            perms = ", ".join(
                f"{p.get('type')}:{p.get('emailAddress', 'anyone')}({p.get('role')})"
                for p in f.get("permissions", [])
            )
            return (
                f"Название: {f['name']}\nID: {f['id']}\nТип: {f['mimeType']}\n"
                f"Изменен: {f.get('modifiedTime', '')}\nСсылка: {f.get('webViewLink', '')}\nДоступ: {perms}"
            )

        if action == "mkdir":
            meta = {"name": name or "Новая папка", "mimeType": "application/vnd.google-apps.folder"}
            if parent:
                meta["parents"] = [parent]
            f = svc.files().create(body=meta, fields="id,name,webViewLink").execute()
            return f"Папка создана: {f['name']}\nID: {f['id']}\nСсылка: {f.get('webViewLink', '')}"

        if action == "rename":
            f = svc.files().update(fileId=fid, body={"name": name}, fields="id,name,webViewLink").execute()
            return f"Переименовано: {f['name']} ({f.get('webViewLink', '')})"

        if action == "move":
            cur = svc.files().get(fileId=fid, fields="parents").execute()
            prev = ",".join(cur.get("parents", []))
            f = svc.files().update(
                fileId=fid, addParents=parent, removeParents=prev, fields="id,name,webViewLink"
            ).execute()
            return f"Перемещено: {f['name']} в папку {parent} ({f.get('webViewLink', '')})"

        if action == "copy":
            body = {}
            if name:
                body["name"] = name
            if parent:
                body["parents"] = [parent]
            f = svc.files().copy(fileId=fid, body=body, fields="id,name,webViewLink").execute()
            return f"Скопировано: {f['name']}\nID: {f['id']}\nСсылка: {f.get('webViewLink', '')}"

        if action == "trash":
            f = svc.files().update(fileId=fid, body={"trashed": True}, fields="id,name").execute()
            return f"Перемещено в корзину: {f['name']} (id={f['id']})"

        if action == "delete_forever":
            svc.files().delete(fileId=fid).execute()
            return f"Файл {fid} удалён навсегда."

        if action == "share":
            if anyone:
                perm = {"type": "anyone", "role": role or "reader"}
            elif email:
                perm = {"type": "user", "role": role or "reader", "emailAddress": email.strip()}
            else:
                return "Укажи email или anyone=true для выдачи доступа."
            svc.permissions().create(fileId=fid, body=perm, sendNotificationEmail=bool(email)).execute()
            f = svc.files().get(fileId=fid, fields="webViewLink").execute()
            return f"Доступ ({perm['role']}) выдан. Ссылка: {f.get('webViewLink', '')}"

        if action == "upload":
            path = os.path.expanduser(local_path.strip())
            if not os.path.isfile(path):
                return f"Локальный файл не найден: {path}"
            meta = {"name": name or os.path.basename(path)}
            if parent:
                meta["parents"] = [parent]
            media = MediaFileUpload(path, resumable=True)
            f = svc.files().create(body=meta, media_body=media, fields="id,name,webViewLink").execute()
            return f"Загружено на Диск: {f['name']}\nID: {f['id']}\nСсылка: {f.get('webViewLink', '')}"

        if action == "download":
            meta = svc.files().get(fileId=fid, fields="name,mimeType").execute()
            mtype = meta["mimeType"]
            fname = re.sub(r'[\\/:*?"<>|]', "_", meta["name"])
            if mtype in EXPORT_MAP:
                exp_mime, ext = EXPORT_MAP[mtype]
                if not fname.endswith(ext):
                    fname += ext
                req = svc.files().export_media(fileId=fid, mimeType=exp_mime)
            else:
                req = svc.files().get_media(fileId=fid)
            out_path = os.path.expanduser(local_path.strip()) if local_path.strip() else f"/tmp/{fname}"
            with io.FileIO(out_path, "wb") as fh:
                dl = MediaIoBaseDownload(fh, req)
                done = False
                while not done:
                    _, done = dl.next_chunk()
            return f"Скачано в {out_path}"

        return f"Неизвестный action для gdrive: {action}"
    except Exception as e:
        return f"Ошибка Google Drive: {e}"


def _read_doc_elements(elements: list) -> str:
    out = []
    for el in elements:
        if "paragraph" in el:
            line = "".join(pe.get("textRun", {}).get("content", "") for pe in el["paragraph"].get("elements", []))
            out.append(line)
        elif "table" in el:
            for row in el["table"].get("tableRows", []):
                cells = [
                    _read_doc_elements(cell.get("content", [])).strip().replace("\n", " ")
                    for cell in row.get("tableCells", [])
                ]
                out.append(" | ".join(cells) + "\n")
    return "".join(out)


def gdocs(
    action: str,
    doc_id: str = "",
    title: str = "",
    text: str = "",
    find_text: str = "",
    replace_text: str = "",
) -> str:
    """Create, read, append, replace, or rewrite Google Docs."""
    try:
        svc = _svc("docs", "v1")
        did = _extract_id(doc_id)

        if action == "create":
            doc = svc.documents().create(body={"title": title or "Новый документ"}).execute()
            did = doc["documentId"]
            if text:
                svc.documents().batchUpdate(
                    documentId=did, body={"requests": [{"insertText": {"location": {"index": 1}, "text": text}}]}
                ).execute()
            return f"Документ создан: {doc.get('title')}\nID: {did}\nСсылка: https://docs.google.com/document/d/{did}/edit"

        if action == "read":
            doc = svc.documents().get(documentId=did).execute()
            body_txt = _read_doc_elements(doc.get("body", {}).get("content", [])).strip()
            return (
                f"Заголовок: {doc.get('title', '')}\nСсылка: https://docs.google.com/document/d/{did}/edit\n\n"
                f"{body_txt[:6000]}"
            )

        if action == "append":
            doc = svc.documents().get(documentId=did).execute()
            content = doc.get("body", {}).get("content", [])
            end_idx = max(1, (content[-1].get("endIndex", 2) - 1) if content else 1)
            payload = text if text.startswith("\n") or end_idx == 1 else "\n" + text
            svc.documents().batchUpdate(
                documentId=did, body={"requests": [{"insertText": {"location": {"index": end_idx}, "text": payload}}]}
            ).execute()
            return f"Текст дописан в документ: https://docs.google.com/document/d/{did}/edit"

        if action == "replace":
            res = svc.documents().batchUpdate(
                documentId=did,
                body={
                    "requests": [
                        {
                            "replaceAllText": {
                                "containsText": {"text": find_text, "matchCase": True},
                                "replaceText": replace_text,
                            }
                        }
                    ]
                },
            ).execute()
            cnt = res.get("replies", [{}])[0].get("replaceAllText", {}).get("occurrencesChanged", 0)
            return f"Заменено вхождений: {cnt}. Ссылка: https://docs.google.com/document/d/{did}/edit"

        if action == "clear_and_write":
            doc = svc.documents().get(documentId=did).execute()
            content = doc.get("body", {}).get("content", [])
            end_idx = (content[-1].get("endIndex", 1) - 1) if content else 1
            reqs = []
            if end_idx > 1:
                reqs.append({"deleteContentRange": {"range": {"startIndex": 1, "endIndex": end_idx}}})
            if text:
                reqs.append({"insertText": {"location": {"index": 1}, "text": text}})
            if reqs:
                svc.documents().batchUpdate(documentId=did, body={"requests": reqs}).execute()
            return f"Документ перезаписан: https://docs.google.com/document/d/{did}/edit"

        return f"Неизвестный action для gdocs: {action}"
    except Exception as e:
        return f"Ошибка Google Docs: {e}"


def _parse_rows(values_json: str) -> list[list]:
    data = json.loads(values_json) if values_json.strip() else []
    if not isinstance(data, list) or (data and not isinstance(data[0], list)):
        raise ValueError("values_json должен быть JSON-массивом строк: [[\"A\", \"B\"], [1, 2]]")
    return data


def gsheets(
    action: str,
    spreadsheet_id: str = "",
    title: str = "",
    range_name: str = "A1:Z100",
    values_json: str = "",
    sheet_name: str = "",
) -> str:
    """Create, inspect, read, write, append, or clear Google Sheets."""
    try:
        svc = _svc("sheets", "v4")
        sid = _extract_id(spreadsheet_id)

        if action == "create":
            body: dict = {"properties": {"title": title or "Новая таблица"}}
            if sheet_name:
                body["sheets"] = [{"properties": {"title": sheet_name}}]
            sp = svc.spreadsheets().create(body=body).execute()
            sid = sp["spreadsheetId"]
            if values_json.strip():
                rows = _parse_rows(values_json)
                tab = sheet_name or sp["sheets"][0]["properties"]["title"]
                svc.spreadsheets().values().update(
                    spreadsheetId=sid,
                    range=f"{tab}!A1",
                    valueInputOption="USER_ENTERED",
                    body={"values": rows},
                ).execute()
            return f"Таблица создана: {title or 'Новая таблица'}\nID: {sid}\nСсылка: {sp.get('spreadsheetUrl', '')}"

        if action == "info":
            sp = svc.spreadsheets().get(spreadsheetId=sid).execute()
            tabs = [
                f"- {s['properties']['title']} (id={s['properties']['sheetId']}, "
                f"{s['properties']['gridProperties'].get('rowCount')}x{s['properties']['gridProperties'].get('columnCount')})"
                for s in sp.get("sheets", [])
            ]
            return f"Таблица: {sp['properties']['title']}\nСсылка: {sp.get('spreadsheetUrl', '')}\nЛисты:\n" + "\n".join(tabs)

        if action == "read":
            res = svc.spreadsheets().values().get(spreadsheetId=sid, range=range_name or "A1:Z100").execute()
            rows = res.get("values", [])
            if not rows:
                return f"Диапазон {range_name} пуст."
            formatted = "\n".join(" | ".join(str(c) for c in row) for row in rows[:150])
            return formatted[:6000]

        if action == "write":
            rows = _parse_rows(values_json)
            res = svc.spreadsheets().values().update(
                spreadsheetId=sid, range=range_name, valueInputOption="USER_ENTERED", body={"values": rows}
            ).execute()
            return f"Обновлено ячеек: {res.get('updatedCells', 0)}. Ссылка: https://docs.google.com/spreadsheets/d/{sid}/edit"

        if action == "append":
            rows = _parse_rows(values_json)
            res = svc.spreadsheets().values().append(
                spreadsheetId=sid,
                range=range_name or "A1",
                valueInputOption="USER_ENTERED",
                insertDataOption="INSERT_ROWS",
                body={"values": rows},
            ).execute()
            upd = res.get("updates", {}).get("updatedRows", len(rows))
            return f"Добавлено строк: {upd}. Ссылка: https://docs.google.com/spreadsheets/d/{sid}/edit"

        if action == "add_tab":
            svc.spreadsheets().batchUpdate(
                spreadsheetId=sid, body={"requests": [{"addSheet": {"properties": {"title": sheet_name or "Лист"}}}]}
            ).execute()
            return f"Лист «{sheet_name}» добавлен: https://docs.google.com/spreadsheets/d/{sid}/edit"

        if action == "clear":
            svc.spreadsheets().values().clear(spreadsheetId=sid, range=range_name).execute()
            return f"Диапазон {range_name} очищен."

        return f"Неизвестный action для gsheets: {action}"
    except Exception as e:
        return f"Ошибка Google Sheets: {e}"


def _build_question_req(q: dict, idx: int) -> dict:
    qtype = (q.get("type") or "text").lower()
    req = bool(q.get("required", False))
    opts = [{"value": str(o)} for o in (q.get("options") or [])]

    if qtype in ("paragraph", "long", "textarea"):
        question = {"textQuestion": {"paragraph": True}}
    elif qtype in ("choice", "radio", "single"):
        question = {"choiceQuestion": {"type": "RADIO", "options": opts or [{"value": "Вариант 1"}]}}
    elif qtype in ("checkbox", "multi", "multiple"):
        question = {"choiceQuestion": {"type": "CHECKBOX", "options": opts or [{"value": "Вариант 1"}]}}
    elif qtype in ("dropdown", "select"):
        question = {"choiceQuestion": {"type": "DROP_DOWN", "options": opts or [{"value": "Вариант 1"}]}}
    elif qtype == "scale":
        question = {"scaleQuestion": {"low": int(q.get("low", 1)), "high": int(q.get("high", 5))}}
    elif qtype == "date":
        question = {"dateQuestion": {"includeTime": bool(q.get("include_time", False))}}
    else:
        question = {"textQuestion": {"paragraph": False}}

    question["required"] = req
    return {
        "createItem": {
            "item": {"title": q.get("title", f"Вопрос {idx + 1}"), "questionItem": {"question": question}},
            "location": {"index": idx},
        }
    }


def gforms(
    action: str,
    form_id: str = "",
    title: str = "",
    description: str = "",
    questions_json: str = "",
) -> str:
    """Create, inspect, add questions to, or read responses from Google Forms."""
    try:
        svc = _svc("forms", "v1")
        fid = _extract_id(form_id)

        if action == "create":
            created = svc.forms().create(body={"info": {"title": title or "Новая форма", "documentTitle": title or "Новая форма"}}).execute()
            fid = created["formId"]
            reqs = []
            if description.strip():
                reqs.append({"updateFormInfo": {"info": {"description": description.strip()}, "updateMask": "description"}})
            if questions_json.strip():
                qs = json.loads(questions_json)
                reqs.extend(_build_question_req(q, i) for i, q in enumerate(qs))
            if reqs:
                svc.forms().batchUpdate(formId=fid, body={"requests": reqs}).execute()
            form = svc.forms().get(formId=fid).execute()
            return (
                f"Форма создана: {form['info'].get('title')}\n"
                f"ID: {fid}\n"
                f"Для прохождения: {form.get('responderUri', '')}\n"
                f"Редактор: https://docs.google.com/forms/d/{fid}/edit"
            )

        if action == "get":
            form = svc.forms().get(formId=fid).execute()
            info = form.get("info", {})
            items = []
            for i, it in enumerate(form.get("items", []), 1):
                items.append(f"{i}. {it.get('title', '(без названия)')}")
            return (
                f"Форма: {info.get('title', '')}\nОписание: {info.get('description', '')}\n"
                f"Для прохождения: {form.get('responderUri', '')}\n"
                f"Редактор: https://docs.google.com/forms/d/{fid}/edit\n"
                f"Вопросы ({len(items)}):\n" + ("\n".join(items) or "(пусто)")
            )

        if action == "add_questions":
            form = svc.forms().get(formId=fid).execute()
            start_idx = len(form.get("items", []))
            qs = json.loads(questions_json)
            reqs = [_build_question_req(q, start_idx + i) for i, q in enumerate(qs)]
            if reqs:
                svc.forms().batchUpdate(formId=fid, body={"requests": reqs}).execute()
            return f"Добавлено вопросов: {len(reqs)}. Редактор: https://docs.google.com/forms/d/{fid}/edit"

        if action == "responses":
            form = svc.forms().get(formId=fid).execute()
            qmap = {}
            for it in form.get("items", []):
                q = it.get("questionItem", {}).get("question", {})
                if q.get("questionId"):
                    qmap[q["questionId"]] = it.get("title", q["questionId"])
            res = svc.forms().responses().list(formId=fid).execute()
            resps = res.get("responses", [])
            if not resps:
                return "Ответов пока нет."
            blocks = []
            for i, r in enumerate(resps[:50], 1):
                who = r.get("respondentEmail", "аноним")
                ts = r.get("lastSubmittedTime", "")
                ans_lines = []
                for qid, ans in (r.get("answers") or {}).items():
                    vals = [t.get("value", "") for t in ans.get("textAnswers", {}).get("answers", [])]
                    ans_lines.append(f"  • {qmap.get(qid, qid)}: {', '.join(vals)}")
                blocks.append(f"[{i}] {who} ({ts})\n" + "\n".join(ans_lines))
            return f"Всего ответов: {len(resps)}\n\n" + "\n\n".join(blocks)[:6000]

        return f"Неизвестный action для gforms: {action}"
    except Exception as e:
        return f"Ошибка Google Forms: {e}"


def _event_bounds(start_time: str, end_time: str) -> tuple[dict, dict]:
    tz = ZoneInfo("Europe/Minsk")
    s_raw = start_time.strip()
    if len(s_raw) == 10:
        d0 = datetime.fromisoformat(s_raw).date()
        d1 = datetime.fromisoformat(end_time.strip()).date() if end_time.strip() else (d0 + timedelta(days=1))
        return {"date": d0.isoformat()}, {"date": d1.isoformat()}
    dt0 = datetime.fromisoformat(s_raw.replace("Z", "+00:00"))
    if dt0.tzinfo is None:
        dt0 = dt0.replace(tzinfo=tz)
    if end_time.strip():
        dt1 = datetime.fromisoformat(end_time.strip().replace("Z", "+00:00"))
        if dt1.tzinfo is None:
            dt1 = dt1.replace(tzinfo=tz)
    else:
        dt1 = dt0 + timedelta(hours=1)
    return (
        {"dateTime": dt0.isoformat(), "timeZone": "Europe/Minsk"},
        {"dateTime": dt1.isoformat(), "timeZone": "Europe/Minsk"},
    )


def gcalendar(
    action: str,
    summary: str = "",
    start_time: str = "",
    end_time: str = "",
    description: str = "",
    location: str = "",
    query: str = "",
    event_id: str = "",
    days: int = 7,
    calendar_id: str = "primary",
) -> str:
    """List, create, update, or delete Google Calendar events (Europe/Minsk)."""
    try:
        svc = _svc("calendar", "v3")
        cid = calendar_id.strip() or "primary"

        if action == "calendars":
            items = svc.calendarList().list().execute().get("items", [])
            if not items:
                return "Календари не найдены."
            return "\n".join(
                f"- {c.get('summary')} | id={c.get('id')}{' [primary]' if c.get('primary') else ''}"
                for c in items
            )

        if action == "list":
            tz = ZoneInfo("Europe/Minsk")
            now = datetime.now(tz)
            if start_time.strip():
                t0_d = _event_bounds(start_time, end_time)[0]
                t_min = t0_d.get("dateTime") or f"{t0_d['date']}T00:00:00+03:00"
            else:
                t_min = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
            if end_time.strip():
                t1_d = _event_bounds(start_time or now.isoformat(timespec="seconds"), end_time)[1]
                t_max = t1_d.get("dateTime") or f"{t1_d['date']}T23:59:59+03:00"
            else:
                t_max = (now + timedelta(days=max(1, int(days or 7)))).isoformat()
            params = {
                "calendarId": cid,
                "timeMin": t_min,
                "timeMax": t_max,
                "singleEvents": True,
                "orderBy": "startTime",
                "maxResults": 35,
            }
            if query.strip():
                params["q"] = query.strip()
            events = svc.events().list(**params).execute().get("items", [])
            if not events:
                return "Событий за этот период нет."
            lines = []
            for ev in events:
                st = ev.get("start", {}).get("dateTime") or ev.get("start", {}).get("date", "")
                en = ev.get("end", {}).get("dateTime") or ev.get("end", {}).get("date", "")
                loc = f" | {ev['location']}" if ev.get("location") else ""
                lines.append(f"- {st[:16]} → {en[:16]} | {ev.get('summary', '(без названия)')}{loc} | id={ev['id']}")
            return "\n".join(lines)

        if action == "create":
            if not start_time.strip():
                return "Укажи start_time (например '2026-12-01 15:00' или '2026-12-01')."
            st, en = _event_bounds(start_time, end_time)
            body: dict = {"summary": summary or "Событие", "start": st, "end": en}
            if description.strip():
                body["description"] = description.strip()
            if location.strip():
                body["location"] = location.strip()
            ev = svc.events().insert(calendarId=cid, body=body).execute()
            return f"Событие создано: {ev.get('summary')}\nID: {ev['id']}\nСсылка: {ev.get('htmlLink', '')}"

        if action == "update":
            if not event_id.strip():
                return "Укажи event_id для обновления."
            patch: dict = {}
            if summary.strip():
                patch["summary"] = summary.strip()
            if description.strip():
                patch["description"] = description.strip()
            if location.strip():
                patch["location"] = location.strip()
            if start_time.strip():
                st, en = _event_bounds(start_time, end_time)
                patch["start"] = st
                if end_time.strip():
                    patch["end"] = en
            elif end_time.strip():
                cur = svc.events().get(calendarId=cid, eventId=event_id.strip()).execute()
                cur_st = cur.get("start", {}).get("dateTime") or cur.get("start", {}).get("date", "")
                _, en = _event_bounds(cur_st, end_time)
                patch["end"] = en
            ev = svc.events().patch(calendarId=cid, eventId=event_id.strip(), body=patch).execute()
            return f"Событие обновлено: {ev.get('summary')} ({ev.get('htmlLink', '')})"

        if action == "delete":
            if not event_id.strip():
                return "Укажи event_id для удаления."
            svc.events().delete(calendarId=cid, eventId=event_id.strip()).execute()
            return f"Событие {event_id.strip()} удалено из календаря."

        return f"Неизвестный action для gcalendar: {action}"
    except Exception as e:
        return f"Ошибка Google Calendar: {e}"
