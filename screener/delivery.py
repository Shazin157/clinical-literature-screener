import base64
import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from email.message import EmailMessage
from email.parser import BytesHeaderParser, BytesParser
from email.policy import SMTP, default
from email.utils import formatdate, make_msgid
from pathlib import Path
from tempfile import NamedTemporaryFile

import requests
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from .core import Failure, RUNTIME
from .email_format import EmailContent, render_email
from .settings import configured

SCOPE="https://www.googleapis.com/auth/gmail.send"
EMAIL_SCOPE="https://www.googleapis.com/auth/userinfo.email"


def address(value):
    if not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",value):
        raise Failure("Enter a valid single email address.")
    return value


def message_sender(raw):
    return str(BytesHeaderParser().parsebytes(raw).get("From",""))


def message_html(raw):
    part=BytesParser(policy=default).parsebytes(raw).get_body(preferencelist=("html",))
    return part.get_content() if part else None


def review_content(row):
    value=row["email_content"]
    return EmailContent.model_validate_json(value) if value else EmailContent()


class Ledger:
    def __init__(self,path=None):
        self.path=Path(path or RUNTIME/"screening.sqlite3")
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with self.tx() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS reviews(
                id TEXT PRIMARY KEY, run TEXT, version INTEGER, recipient TEXT, subject TEXT, body TEXT,
                mime BLOB, digest TEXT, fingerprint TEXT, state TEXT, report TEXT, provider_id TEXT,
                updated REAL, UNIQUE(run,version))""")
            db.execute("""CREATE TABLE IF NOT EXISTS audit(run TEXT,review TEXT,action TEXT,at REAL,detail TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS email_selections(id TEXT PRIMARY KEY, email_content TEXT NOT NULL)""")

    @contextmanager
    def tx(self):
        db=sqlite3.connect(self.path,timeout=10)
        db.row_factory=sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def event(self,db,row,action,detail=""):
        db.execute("INSERT INTO audit VALUES (?,?,?,?,?)",(row["run"],row["id"],action,time.time(),detail))

    def latest(self,run):
        with self.tx() as db:
            row=db.execute("""SELECT reviews.*, email_content FROM reviews LEFT JOIN email_selections USING(id)
                WHERE run=? ORDER BY version DESC LIMIT 1""",(run,)).fetchone()
            return dict(row) if row else None

    def store_review(self,db,run,version,recipient,subject,body,report_json,state,sender,html,content=None):
        if recipient:
            address(recipient)
        if not subject.strip() or len(subject)>180 or "\r" in subject or "\n" in subject:
            raise Failure("Subject must be a single line, 1–180 characters.")
        msg=EmailMessage(policy=SMTP)
        if recipient:
            msg["To"]=recipient
        if sender:
            msg["From"]=address(sender)
        msg["Subject"]=subject
        msg["Message-ID"]=make_msgid()
        msg["Date"]=formatdate(localtime=False)
        msg.set_content(body)
        if html:
            msg.add_alternative(html,subtype="html")
        raw=msg.as_bytes()
        digest=hashlib.sha256(raw).hexdigest()
        fp=hashlib.sha256(json.dumps([recipient,subject,body],ensure_ascii=False).encode()).hexdigest()
        rid=uuid.uuid4().hex
        db.execute("INSERT INTO reviews VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (rid,run,version,recipient,subject,body,raw,digest,fp,state,report_json,"",time.time()))
        if content is not None:
            db.execute("INSERT INTO email_selections VALUES (?,?)",(rid,content.model_dump_json()))
        self.event(db,{"id":rid,"run":run},state,digest)
        return rid

    def put(self,run,recipient,subject,body,report,previous=None,*,sender=None):
        if sender is None:
            sender=recipient
        with self.tx() as db:
            prior=db.execute("""SELECT reviews.*, email_content FROM reviews LEFT JOIN email_selections USING(id)
                WHERE run=? ORDER BY version DESC LIMIT 1""",(run,)).fetchone()
            if prior:
                if not previous or prior["id"]!=previous or prior["state"]!="revising":
                    raise Failure("Review was already changed or closed.")
                db.execute("UPDATE reviews SET state='superseded' WHERE id=?",(previous,))
            elif previous:
                raise Failure("Stale revision.")
            content=review_content(prior) if prior and prior["email_content"] else None
            if content is not None:
                body=report.plain(content=content)
            return self.store_review(db,run,prior["version"]+1 if prior else 1,recipient,subject,body,
                                     report.model_dump_json(),"ready" if report.cleared else "blocked",
                                     sender,render_email(report,content),content)

    def update_envelope(self,rid,recipient,subject,sender,*,format_report=False,content=None):
        if recipient:
            address(recipient)
        if sender:
            address(sender)
        with self.tx() as db:
            row=db.execute("""SELECT reviews.*, email_content FROM reviews LEFT JOIN email_selections USING(id)
                WHERE reviews.id=?""",(rid,)).fetchone()
            if not row or row["state"] not in {"ready","failed"}:
                raise Failure("This version is no longer available for email edits.")
            current_sender=message_sender(row["mime"])
            html=message_html(row["mime"])
            body=row["body"]
            saved_content=review_content(row)
            content_changed=content is not None and content!=saved_content
            selected=content if content_changed else (saved_content if row["email_content"] else None)
            upgrade=format_report and html is None
            if (recipient,subject,sender)==(row["recipient"],row["subject"],current_sender) and not (upgrade or content_changed):
                return rid
            if upgrade or content_changed:
                from .workflow import Report
                report=Report.model_validate_json(row["report"])
                html=render_email(report,selected)
                if content_changed:
                    body=report.plain(content=selected)
            db.execute("UPDATE reviews SET state='superseded' WHERE id=?",(rid,))
            self.event(db,row,"email_preview_changed" if content_changed else "email_envelope_changed")
            return self.store_review(db,row["run"],row["version"]+1,recipient,subject,body,
                                     row["report"],"ready",sender,html,selected)

    def can_revise(self,run):
        with self.tx() as db:
            return not self.has_revision(db,run)

    @staticmethod
    def has_revision(db,run):
        return db.execute("SELECT 1 FROM audit WHERE run=? AND action='revising'",(run,)).fetchone() is not None

    def transition(self,rid,allowed,state,detail=""):
        with self.tx() as db:
            row=db.execute("SELECT * FROM reviews WHERE id=?",(rid,)).fetchone()
            if not row or row["state"] not in allowed:
                raise Failure("This version is no longer available for that action.")
            if state=="revising" and self.has_revision(db,row["run"]):
                raise Failure("Human revision limit reached.")
            db.execute("UPDATE reviews SET state=?,updated=? WHERE id=?",(state,time.time(),rid))
            self.event(db,row,state,detail)

    def approve(self,rid,digest,recipient,transport,*,sender=None):
        with self.tx() as db:
            row=db.execute("SELECT * FROM reviews WHERE id=?",(rid,)).fetchone()
            if not row or row["state"] not in ("ready","failed") or not recipient or row["recipient"]!=address(recipient):
                raise Failure("This version or recipient is ineligible for sending.")
            if digest!=row["digest"] or hashlib.sha256(row["mime"]).hexdigest()!=digest:
                raise Failure("Approved message checksum differs from preview.")
            if sender and message_sender(row["mime"])!=address(sender):
                raise Failure("The configured sender has changed. Prepare a new email preview.")
            dup=db.execute("""SELECT id FROM reviews WHERE fingerprint=? AND state IN
                ('in_flight','unknown','accepted_by_gmail','delivered_verified')""",(row["fingerprint"],)).fetchone()
            if dup:
                raise Failure("An identical message already has a delivery attempt. Inspect the mailbox.")
            self.event(db,row,"approved",digest)
            db.execute("UPDATE reviews SET state='in_flight',updated=? WHERE id=?",(time.time(),rid))
            self.event(db,row,"in_flight")
            raw=row["mime"]
        state,receipt="unknown",""
        try:
            receipt=transport(raw)
            if receipt:
                state="accepted_by_gmail"
        except DefiniteFailure as exc:
            state="failed"
            receipt=str(exc)
        except Exception:
            state="unknown"
        with self.tx() as db:
            db.execute("UPDATE reviews SET state=?,provider_id=?,updated=? WHERE id=?",(state,receipt,time.time(),rid))
            self.event(db,row,state,receipt)
        return state


class DefiniteFailure(Failure):
    pass


def gmail_token_path():
    return Path(os.getenv("GMAIL_OAUTH_TOKEN_FILE") or Path.home()/".clinical-screener"/"gmail-token.json")


def gmail_sender(token_info=None):
    if token_info is None:
        try:
            token_info=json.loads(gmail_token_path().read_text(encoding="utf-8-sig"))
        except (OSError,ValueError):
            token_info={}
    identity=token_info.get("sender_email") if isinstance(token_info,dict) else None
    if identity:
        return address(identity)
    return configured("GMAIL_TEST_RECIPIENT").strip()


def gmail_send(raw):
    try:
        token_info=json.loads(gmail_token_path().read_text(encoding="utf-8-sig"))
        creds=Credentials.from_authorized_user_info(token_info,[SCOPE])
        if not creds.valid:
            creds.refresh(lambda *args,**kwargs: Request()(*args,**{**kwargs,"timeout":20}))
    except Exception:
        raise DefiniteFailure("Gmail authorization unavailable. Run the desktop OAuth setup.") from None
    if message_sender(raw)!=gmail_sender(token_info):
        raise DefiniteFailure("The connected Gmail account has changed. Update and approve a new email preview.")
    response=requests.post("https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
        headers={"Authorization":"Bearer "+creds.token},json={"raw":base64.urlsafe_b64encode(raw).decode()},
        allow_redirects=False,timeout=(5,25))
    if response.status_code in {400,401,403,404,413,429}:
        raise DefiniteFailure(f"Gmail rejected the request (HTTP {response.status_code}).")
    if response.status_code!=200:
        raise Failure("Uncertain provider response.")
    return response.json()["id"]


def authorize():
    from dotenv import load_dotenv
    from google.auth.transport.requests import AuthorizedSession
    from google_auth_oauthlib.flow import InstalledAppFlow
    load_dotenv()
    path=configured("GMAIL_OAUTH_CLIENT_FILE")
    if not path or not Path(path).is_file():
        raise SystemExit("Set GMAIL_OAUTH_CLIENT_FILE to your desktop OAuth client JSON.")
    token=gmail_token_path()
    token.parent.mkdir(parents=True,exist_ok=True)
    creds=InstalledAppFlow.from_client_secrets_file(path,[SCOPE,"openid",EMAIL_SCOPE]).run_local_server(
        port=0, prompt="select_account consent",
        authorization_prompt_message="Open this URL in your browser to connect your Gmail sender: {url}")
    try:
        with AuthorizedSession(creds) as session:
            response=session.get("https://openidconnect.googleapis.com/v1/userinfo",timeout=10)
            response.raise_for_status()
            profile=response.json()
        if profile.get("email_verified") is not True:
            raise ValueError("Sender identity is unverified.")
        sender=address(profile["email"])
    except (requests.RequestException, KeyError, ValueError, Failure):
        raise SystemExit("Could not verify the connected Google account. Existing authorization retained.") from None
    with NamedTemporaryFile(dir=token.parent,mode="w",encoding="utf8",delete=False) as pending:
        json.dump({**json.loads(creds.to_json()),"sender_email":sender},pending)
    try:
        os.replace(pending.name,token)
    finally:
        Path(pending.name).unlink(missing_ok=True)
    print("Gmail authorization saved.")


if __name__=="__main__":
    authorize()

