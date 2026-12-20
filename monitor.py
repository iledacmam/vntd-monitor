import base64
from datetime import datetime, timedelta, timezone
import email
from email.header import decode_header
import html
import imaplib
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

socket.setdefaulttimeout(15)
WARSAW_TZ = ZoneInfo("Europe/Warsaw")
TASKS_FILE = "tasks.json"

# 1. Marki rozgrzewkowe (ignorowane w alertach i zadaniach)
IGNORED_ITEMS = [
    "zara",
    "massimo dutti",
    "h&m",
    "reserved",
    "bershka",
    "stradivarius",
    "pull&bear",
    "mango",
    "cos",
    "arket",
]

# 2. Śmieci Vinted do wycięcia (sprawdzane w temacie ORAZ w treści, PL + EN)
NOISE_PATTERNS = (
    "was favourited",
    "was favorited",
    "favourited your",
    "favorited your",
    "added to favourites",
    "added to favorites",
    "do swoich ulubionych",
    "do ulubionych",
    "dodano do ulubionych",
    "polubił(a) twój przedmiot",
    "dodał(a) nowy przedmiot",
    "dodała nowy przedmiot",
    "dodał nowy przedmiot",
    "wystawił(a) nowy przedmiot",
    "wystawiła nowy przedmiot",
    "wystawił nowy przedmiot",
    "uploaded a new item",
    "listed a new item",
    "just listed",
    "nowe przedmioty od",
    "new items from",
    "obniżył(a) cenę",
    "obniżył cenę",
    "obniżyła cenę",
    "dropped the price",
    "price drop",
    "dostępna z rabatem",
    "jest teraz tańsz",
    "is now cheaper",
    "regulamin",
    "terms & conditions",
    "zaproś znajomych",
    "poleć vinted",
    "invite your friends",
    "nowy komentarz w twoim profilu",
    "numer telefonu, który dodał",
)

IMAP_SERVERS = {
    "wp.pl": "imap.wp.pl",
    "o2.pl": "poczta.o2.pl",
    "tlen.pl": "poczta.o2.pl",
    "go2.pl": "poczta.o2.pl",
    "interia.pl": "poczta.interia.pl",
    "interia.eu": "poczta.interia.pl",
    "poczta.fm": "poczta.interia.pl",
    "vip.interia.pl": "poczta.interia.pl",
    "1gb.pl": "poczta.interia.pl",
    "2gb.pl": "poczta.interia.pl",
}

MONTHS_EN = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)

TYPE_ORDER = {"pakowanie": 0, "oferta": 1, "wiadomosc": 2}

FOLDER_KEYWORDS = (
    "spam",
    "junk",
    "lists",
    "pozostałe",
    "pozostale",
    "pozosta&aui-e",
    "inne",
    "oferty",
    "powiadomienia",
    "społeczności",
    "spolecznosci",
    "spo&aui-eczno",
    "newsletter",
    "other",
    "promotions",
    "social",
    "updates",
)


def now_warsaw_str():
    return datetime.now(WARSAW_TZ).strftime("%d.%m %H:%M")


def get_imap_since_date(days_back=2):
    dt = datetime.now(timezone.utc) - timedelta(days=days_back)
    return f"{dt.day:02d}-{MONTHS_EN[dt.month - 1]}-{dt.year}"


def sort_tasks_list(tasks):
    return sorted(
        tasks,
        key=lambda t: (
            str(t.get("profile", "")).lower(),
            TYPE_ORDER.get(t.get("type", ""), 9),
            str(t.get("created_at", "")),
        ),
    )


def github_get_tasks(repo, gh_token):
    url = f"https://api.github.com/repos/{repo}/contents/{TASKS_FILE}"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {gh_token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "Vinted-Monitor-Bot",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    raw_content = base64.b64decode(data["content"]).decode("utf-8")
    parsed = json.loads(raw_content)
    tasks = parsed.get("tasks", []) if isinstance(parsed, dict) else parsed
    return tasks, data["sha"]


def github_put_tasks(repo, gh_token, tasks, sha, message="Update tasks.json"):
    url = f"https://api.github.com/repos/{repo}/contents/{TASKS_FILE}"
    payload_str = json.dumps({"tasks": sort_tasks_list(tasks)}, ensure_ascii=False, indent=2)
    b64_content = base64.b64encode(payload_str.encode("utf-8")).decode("ascii")
    body = json.dumps({
        "message": message,
        "content": b64_content,
        "sha": sha,
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="PUT",
        headers={
            "Authorization": f"Bearer {gh_token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "Vinted-Monitor-Bot",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        resp.read()


def apply_events_and_save(events):
    if not events:
        return

    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()

    if repo and gh_token:
        for attempt in range(4):
            try:
                tasks, sha = github_get_tasks(repo, gh_token)
                for ev in events:
                    if ev[0] == "complete_packing":
                        tasks = complete_packing_task(tasks, ev[1], ev[2])
                    elif ev[0] == "upsert":
                        tasks = upsert_task(tasks, ev[1], ev[2], ev[3], ev[4], ev[5])
                github_put_tasks(repo, gh_token, tasks, sha)
                return
            except urllib.error.HTTPError as e:
                if e.code == 409 and attempt < 3:
                    time.sleep(0.6)
                    continue
                raise

    tasks = []
    if os.path.exists(TASKS_FILE):
        with open(TASKS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            tasks = data.get("tasks", []) if isinstance(data, dict) else []
    for ev in events:
        if ev[0] == "complete_packing":
            tasks = complete_packing_task(tasks, ev[1], ev[2])
        elif ev[0] == "upsert":
            tasks = upsert_task(tasks, ev[1], ev[2], ev[3], ev[4], ev[5])
    with open(TASKS_FILE, "w", encoding="utf-8") as f:
        json.dump({"tasks": sort_tasks_list(tasks)}, f, ensure_ascii=False, indent=2)


def decode_mime_str(value):
    if not value:
        return ""
    parts = decode_header(value)
    decoded = []
    for part, charset in parts:
        if isinstance(part, bytes):
            for enc in (charset, "utf-8", "iso-8859-2", "windows-1250", "latin-1"):
                if not enc:
                    continue
                try:
                    decoded.append(part.decode(enc, errors="replace"))
                    break
                except LookupError:
                    continue
        else:
            decoded.append(str(part))
    return "".join(decoded).strip()


def clean_html_to_text(raw_html):
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", raw_html)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def extract_body(msg):
    plain_parts = []
    html_parts = []

    if msg.is_multipart():
        for part in msg.walk():
            content_type = part.get_content_type()
            disposition = str(part.get("Content-Disposition") or "")
            if "attachment" in disposition.lower():
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="replace")
            except LookupError:
                text = payload.decode("utf-8", errors="replace")

            if content_type == "text/plain":
                plain_parts.append(text)
            elif content_type == "text/html":
                html_parts.append(text)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="replace")
            except LookupError:
                text = payload.decode("utf-8", errors="replace")
            if msg.get_content_type() == "text/html":
                html_parts.append(text)
            else:
                plain_parts.append(text)

    if plain_parts:
        raw = "\n".join(plain_parts)
        cleaned = re.sub(r"\s+", " ", raw).strip()
    elif html_parts:
        cleaned = clean_html_to_text("\n".join(html_parts))
    else:
        return ""

    cleaned = re.split(
        r"(?:Ten e-mail został wysłany przez Vinted|This email was sent by Vinted)",
        cleaned,
        flags=re.IGNORECASE,
    )[0].strip()
    return cleaned


def get_folders_to_scan(mail):
    folders = ["INBOX"]
    status, folder_list = mail.list()
    if status == "OK" and folder_list:
        for item in folder_list:
            if not item:
                continue
            line = item.decode("utf-8", errors="replace").strip()
            m = re.match(r'^\(([^)]*)\)\s+(?:"[^"]*"|NIL|\S+)\s+(.+)$', line)
            if m:
                flags = m.group(1).lower()
                if "\\noselect" in flags:
                    continue
                folder_name = m.group(2).strip()
                if folder_name.startswith('"') and folder_name.endswith('"'):
                    folder_name = folder_name[1:-1]
            else:
                match = re.search(r'"([^"]+)"\s*$', line)
                folder_name = match.group(1) if match else line.split()[-1].strip('"')

            lower_name = folder_name.lower()
            if any(kw in lower_name for kw in FOLDER_KEYWORDS) and folder_name not in folders:
                folders.append(folder_name)
    return folders


def send_telegram(token, chat_id, text):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        resp.read()


def is_vinted_message(sender, subject, body):
    combined = f"{sender}\n{subject}\n{body[:1500]}".lower()
    return "vinted" in combined


def is_warmup_item(item_title, fallback_subject=""):
    target = (item_title or fallback_subject).lower()
    return any(re.search(rf"\b{re.escape(brand)}\b", target) for brand in IGNORED_ITEMS)


def classify_vinted_email(lower_subject, lower_body):
    # 1. Etykieta wysyłkowa (zamyka zadanie pakowania w tle)
    if any(p in lower_subject or p in lower_body for p in (
        "etykieta wysyłkowa",
        "twoja etykieta wysyłkowa jest załączona",
        "shipping label",
        "your shipping label is attached",
    )):
        return "label"

    # 2. SPRZEDAŻ
    if (
        "twój przedmiot został sprzedany" in lower_subject
        or "przedmiot został sprzedany" in lower_subject
        or "your item has been sold" in lower_subject
        or "you sold" in lower_subject
        or ("kupił(a)" in lower_body and "chce kupić" not in lower_body)
        or "has bought your" in lower_body
        or "bought your item" in lower_body
    ):
        return "sale"

    # 3. OFERTA CENOWA
    if (
        "nowa oferta" in lower_subject
        or "propozycja ceny" in lower_subject
        or "new offer" in lower_subject
        or "chce kupić od ciebie" in lower_body
        or "w niższej cenie" in lower_body
        or "wants to buy" in lower_body
        or "made an offer" in lower_body
    ):
        return "offer"

    # 4. WIADOMOŚĆ OD KUPUJĄCEGO
    if (
        "nowa wiadomość" in lower_subject
        or "new message" in lower_subject
        or "przesyła ci wiadomość" in lower_body
        or "wysłał(a) ci wiadomość" in lower_body
        or "sent you a message" in lower_body
        or "messaged you" in lower_body
    ):
        return "message"

    # 5. Wycinamy znane śmieci (sprawdzamy temat I początek treści)
    combined_check = f"{lower_subject}\n{lower_body[:600]}"
    if any(p in combined_check for p in NOISE_PATTERNS):
        return None

    # 6. Bezpiecznik: każdy inny mail (spory, blokady, opinie, KYC) wpada na TG bez dodawania do /zadania
    return "other"


def extract_sale_details(subject, body):
    curr = r"(?:zł|PLN|EUR|€|SEK|DKK)"
    amt = rf"(?:{curr}\s*\d[\d\s,.]*|\d[\d\s,.]*\s*{curr})"
    m = re.search(
        rf"([a-zA-Z0-9._-]+)\s+(?:kupił\(a\)|bought|purchased)\s+(.+?)\s+({amt})",
        body,
        flags=re.IGNORECASE,
    )
    if m:
        return m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
    return None, subject, ""


def extract_offer_details(subject, body):
    buyer_m = re.search(r"([a-zA-Z0-9._-]+)\s+(?:chce kupić od Ciebie|wants to buy|made an offer)", body)
    buyer = buyer_m.group(1).strip() if buyer_m else None

    item = ""
    sub_m = re.search(r"(?:ogłoszenia:|offer (?:on|for))\s*(.+)$", subject, flags=re.IGNORECASE)
    if sub_m:
        item = sub_m.group(1).strip()
    else:
        body_m = re.search(
            r"(?:chce kupić od Ciebie|wants to buy)\s+(.+?)\s+(?:w niższej cenie|for a lower price)",
            body,
            flags=re.IGNORECASE,
        )
        if body_m:
            item = body_m.group(1).strip()

    curr = r"(?:zł|PLN|EUR|€|SEK|DKK)"
    amt = rf"(?:{curr}\s*\d[\d\s,.]*|\d[\d\s,.]*\s*{curr})"
    price_m = re.search(
        rf"(?:Nowa oferta|New offer):\s*({amt}(?:\s*(?:zamiast|instead of)\s*{amt})?)",
        body,
        flags=re.IGNORECASE,
    )
    price = price_m.group(1).strip() if price_m else ""
    return buyer, item, price


def extract_message_details(subject, body):
    buyer_m = re.search(
        r"([a-zA-Z0-9._-]+)\s+(?:przesyła Ci wiadomość|wysłał\(a\) Ci wiadomość|sent you a message|messaged you)",
        body,
    )
    buyer = buyer_m.group(1).strip() if buyer_m else None

    item = ""
    sub_m = re.search(r"(?:ogłoszenia:|about|regarding)\s*:?\s*(.+)$", subject, flags=re.IGNORECASE)
    if sub_m:
        item = sub_m.group(1).strip()
    else:
        body_m = re.search(
            r"(?:na temat ogłoszenia:|sent you a message about)\s*(.+?)\.",
            body,
            flags=re.IGNORECASE,
        )
        if body_m:
            item = body_m.group(1).strip()
    return buyer, item


def extract_label_item(subject, body):
    body_m = re.search(
        r"(?:Przedmiot|Item):\s*(.+?)\s*(?:Rozmiar przesyłki|Numer śledzenia|Wysłać do|Numer transakcji|Parcel size|Tracking|$)",
        body,
        flags=re.IGNORECASE,
    )
    if body_m:
        return body_m.group(1).strip()
    sub_m = re.search(r"^(.+?)\s+(?:etykieta wysyłkowa|shipping label)", subject, flags=re.IGNORECASE)
    if sub_m:
        return sub_m.group(1).strip()
    return ""


def norm_text(val):
    return re.sub(r"\s+", " ", (val or "").strip().lower())


def upsert_task(tasks, task_type, profile, buyer, item, price=""):
    buyer_n = norm_text(buyer)
    item_n = norm_text(item)

    if task_type == "pakowanie":
        tasks = [
            t for t in tasks
            if not (
                t.get("profile") == profile
                and t.get("type") in ("oferta", "wiadomosc")
                and (
                    (buyer_n and norm_text(t.get("buyer")) == buyer_n)
                    or (item_n and norm_text(t.get("item")) == item_n)
                )
            )
        ]

    for t in tasks:
        if (
            t.get("type") == task_type
            and t.get("profile") == profile
            and norm_text(t.get("buyer")) == buyer_n
            and norm_text(t.get("item")) == item_n
        ):
            if price:
                t["price"] = price
            t["created_at"] = now_warsaw_str()
            return tasks

    tasks.append({
        "type": task_type,
        "profile": profile,
        "buyer": buyer or "nieznany",
        "item": item or "(brak nazwy)",
        "price": price,
        "created_at": now_warsaw_str(),
    })
    return tasks


def complete_packing_task(tasks, profile, item):
    item_n = norm_text(item)
    removed = False
    new_tasks = []

    for t in tasks:
        if not removed and t.get("type") == "pakowanie" and t.get("profile") == profile:
            t_item = norm_text(t.get("item"))
            if item_n and (item_n in t_item or t_item in item_n):
                removed = True
                continue
        new_tasks.append(t)

    if not removed:
        new_tasks = []
        for t in tasks:
            if not removed and t.get("type") == "pakowanie" and t.get("profile") == profile:
                removed = True
                continue
            new_tasks.append(t)

    return new_tasks


def scan_mailbox(host, login_email, password, redirected_map=None, single_profile=None):
    found_messages = []
    events = []
    since_date = get_imap_since_date(days_back=2)
    mail = imaplib.IMAP4_SSL(host, 993)
    try:
        mail.login(login_email, password)
        for folder in get_folders_to_scan(mail):
            safe_folder = folder.replace('"', '\\"')
            status, _ = mail.select(f'"{safe_folder}"')
            if status != "OK":
                continue

            status, data = mail.search(None, "UNSEEN", "SINCE", since_date)
            if status != "OK" or not data or not data[0]:
                continue

            for num in data[0].split():
                res, msg_data = mail.fetch(num, "(BODY.PEEK[])")
                if res != "OK" or not msg_data or not msg_data[0]:
                    continue

                raw_email = msg_data[0][1]
                msg = email.message_from_bytes(raw_email)

                sender = decode_mime_str(msg.get("From"))
                subject = decode_mime_str(msg.get("Subject"))
                body = extract_body(msg)

                if not is_vinted_message(sender, subject, body):
                    continue

                mail.store(num, "+FLAGS", "\\Seen")

                lower_subject = subject.lower()
                lower_body = body.lower()
                msg_kind = classify_vinted_email(lower_subject, lower_body)

                if not msg_kind:
                    continue

                if single_profile:
                    profile_label = f"{single_profile} ({login_email})"
                else:
                    routing_headers = " ".join([
                        decode_mime_str(msg.get("To")),
                        decode_mime_str(msg.get("Delivered-To")),
                        decode_mime_str(msg.get("X-Original-To")),
                        decode_mime_str(msg.get("X-Forwarded-To")),
                        body[:1000],
                    ]).lower()

                    matched_name = None
                    matched_addr = None
                    for addr, name in (redirected_map or {}).items():
                        if addr.strip().lower() in routing_headers:
                            matched_name = name
                            matched_addr = addr.strip()
                            break

                    profile_label = f"{matched_name} ({matched_addr})" if matched_name else "Nieznany profil (inbox.lv)"

                if msg_kind == "label":
                    item_title = extract_label_item(subject, body)
                    if not is_warmup_item(item_title, subject):
                        events.append(("complete_packing", profile_label, item_title))
                    continue

                buyer = None
                if msg_kind == "sale":
                    buyer, item_title, price = extract_sale_details(subject, body)
                    if is_warmup_item(item_title, subject):
                        continue
                    events.append(("upsert", "pakowanie", profile_label, buyer, item_title, price))
                    header = "<b>SPRZEDANE ! 💶</b>"

                elif msg_kind == "offer":
                    buyer, item_title, price = extract_offer_details(subject, body)
                    if is_warmup_item(item_title, subject):
                        continue
                    events.append(("upsert", "oferta", profile_label, buyer, item_title, price))
                    header = "<b>PROPOZYCJA CENY 🏷️</b>"

                elif msg_kind == "message":
                    buyer, item_title = extract_message_details(subject, body)
                    if is_warmup_item(item_title, subject):
                        continue
                    events.append(("upsert", "wiadomosc", profile_label, buyer, item_title, ""))
                    header = "🛍️ <b>Nowa wiadomość Vinted!</b>"

                else:
                    header = "📩 <b>Inny mail Vinted (sprawdź)</b>"

                snippet = body[:350] + ("..." if len(body) > 350 else "")
                found_messages.append({
                    "header": header,
                    "profile": profile_label,
                    "buyer": buyer,
                    "subject": subject or "(Brak tematu)",
                    "snippet": snippet or "(Brak treści tekstowej)",
                })
    finally:
        try:
            mail.logout()
        except Exception:
            pass

    return found_messages, events


def main():
    token = os.environ.get("TELEGRAM_TOKEN", "").strip()
    chat_id = (os.environ.get("TELEGRAM_CHAT_ID") or os.environ.get("CHAT_ID") or "").strip()
    accounts_raw = os.environ.get("ACCOUNTS_JSON", "").strip()
    event_name = os.environ.get("GITHUB_EVENT_NAME", "").strip()
    client_command = os.environ.get("CLIENT_COMMAND", "").strip().lower()

    if not token or not chat_id:
        raise RuntimeError("Brakuje sekretu TELEGRAM_TOKEN lub TELEGRAM_CHAT_ID.")

    if not accounts_raw:
        raise RuntimeError("Brakuje sekretu ACCOUNTS_JSON.")

    config = json.loads(accounts_raw)
    collector_email = config.get("collector_email", "").strip()
    collector_pass = config.get("collector_haslo", "")
    redirected_accounts = config.get("konta", {})
    direct_imap_accounts = config.get("direct_imap", {})

    all_new_messages = []
    all_events = []
    login_errors = []
    active_redirected = 0
    active_direct = 0

    if collector_email and collector_pass and redirected_accounts:
        try:
            msgs, evs = scan_mailbox(
                host="mail.inbox.lv",
                login_email=collector_email,
                password=collector_pass,
                redirected_map=redirected_accounts,
            )
            all_new_messages.extend(msgs)
            all_events.extend(evs)
            active_redirected = len(redirected_accounts)
        except Exception as exc:
            login_errors.append(f"• Agregator ({collector_email}): {exc}")

    for addr, details in direct_imap_accounts.items():
        clean_addr = addr.strip()
        passwd = details.get("haslo", "")
        label = details.get("nazwa", clean_addr)
        domain = clean_addr.split("@")[-1].lower() if "@" in clean_addr else ""
        imap_host = details.get("imap_server") or IMAP_SERVERS.get(domain)

        if not imap_host:
            login_errors.append(f"• {label} ({clean_addr}): nieznany serwer IMAP dla domeny {domain}")
            continue

        try:
            msgs, evs = scan_mailbox(
                host=imap_host,
                login_email=clean_addr,
                password=passwd,
                single_profile=label,
            )
            all_new_messages.extend(msgs)
            all_events.extend(evs)
            active_direct += 1
        except Exception as exc:
            login_errors.append(f"• {label} ({clean_addr}): {exc}")

    apply_events_and_save(all_events)

    for item in all_new_messages:
        buyer_line = f"🛒 <b>Kupujący:</b> <code>{html.escape(item['buyer'])}</code>\n" if item.get("buyer") else ""
        alert = (
            f"{item['header']}\n"
            f"👤 <b>Profil:</b> {html.escape(item['profile'])}\n"
            f"{buyer_line}"
            f"📌 <b>Temat:</b> {html.escape(item['subject'])}\n"
            f"📝 <b>Treść:</b> {html.escape(item['snippet'])}"
        )
        send_telegram(token, chat_id, alert)

    is_manual_scan = (
        event_name == "workflow_dispatch"
        or (event_name == "repository_dispatch" and client_command != "/cron")
    )

    if is_manual_scan or login_errors:
        total_active = active_redirected + active_direct
        summary_lines = [
            "✅ <b>Skanowanie zakończone!</b>",
            f"📊 Aktywne konta: <b>{total_active}</b> (przekierowane: {active_redirected}, direct IMAP: {active_direct})",
            f"📬 Nowe powiadomienia Vinted: <b>{len(all_new_messages)}</b>",
        ]
        if login_errors:
            summary_lines.append("\n⚠️ <b>Błędy logowania:</b>")
            summary_lines.extend(html.escape(err) for err in login_errors)

        send_telegram(token, chat_id, "\n".join(summary_lines))


if __name__ == "__main__":
    main()
