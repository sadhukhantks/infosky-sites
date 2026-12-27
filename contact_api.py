"""Website server for Infosky Global ERP: serves index.html and receives queries and feedback.

Install:  uv pip install fastapi uvicorn sqlalchemy pymysql
Run:      uvicorn contact_api:app --host 127.0.0.1 --port 8010 --proxy-headers

Environment variables:
  DATABASE_URL   mysql+pymysql://user:password@localhost/dbname   (URL-encode special characters)
  SMTP_USER      Gmail address that sends the alert     (optional)
  SMTP_PASSWORD  Gmail App Password for that address    (optional)
  NOTIFY_TO      where alerts go; defaults to SMTP_USER (optional)

The table site_messages is created on first start. Every message is saved there
even if the email alert fails. In Nginx, proxy the site to port 8010 and set:
  proxy_set_header X-Forwarded-For $remote_addr;
"""
import logging
import os
import smtplib
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Literal

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Column, DateTime, Integer, MetaData, String, Table, Text, create_engine

log = logging.getLogger("site")
engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
meta = MetaData()
messages = Table(
    "site_messages", meta,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("kind", String(10), nullable=False),
    Column("name", String(100)), Column("company", String(150)),
    Column("phone", String(20)), Column("email", String(150)),
    Column("topic", String(60)), Column("rating", Integer),
    Column("message", Text, nullable=False),
    Column("created_at", DateTime, nullable=False),  # UTC
    mysql_charset="utf8mb4",
)
meta.create_all(engine)
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

LIMIT, WINDOW = 5, 600  # 5 messages per IP address in 10 minutes
recent: dict[str, deque] = defaultdict(deque)


class SiteMessage(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    kind: Literal["query", "feedback"]
    name: str = Field("", max_length=100)
    company: str = Field("", max_length=150)
    phone: str = Field("", max_length=20, pattern=r"^[0-9+\s\-]*$")
    email: str = Field("", max_length=150, pattern=r"^$|^[^@\s]+@[^@\s]+\.[^@\s]+$")
    topic: str = Field("", max_length=60)
    rating: int | None = Field(None, ge=1, le=5)
    message: str = Field(min_length=1, max_length=3000)
    url: str = ""  # hidden field: people leave it empty, bots fill it

    @model_validator(mode="after")
    def required_fields(self):
        if self.kind == "query" and not (self.name and self.phone):
            raise ValueError("name and phone are required")
        if self.kind == "feedback" and self.rating is None:
            raise ValueError("rating is required")
        return self


def check_rate(ip: str) -> None:
    now = time.monotonic()
    for key in [k for k, q in recent.items() if q and now - q[-1] > WINDOW]:
        del recent[key]
    q = recent[ip]
    while q and now - q[0] > WINDOW:
        q.popleft()
    if len(q) >= LIMIT:
        raise HTTPException(429, "Too many messages")
    q.append(now)


def send_alert(row: dict) -> None:
    user, password = os.getenv("SMTP_USER"), os.getenv("SMTP_PASSWORD")
    if not (user and password):
        return
    try:
        mail = EmailMessage()
        mail["Subject"] = " ".join(f"Website {row['kind']}: {row['topic']}".split())
        mail["From"], mail["To"] = user, os.getenv("NOTIFY_TO") or user
        if row["email"]:
            mail["Reply-To"] = row["email"]
        mail.set_content("\n".join(f"{k}: {v}" for k, v in row.items() if v not in ("", None)))
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as s:
            s.login(user, password)
            s.send_message(mail)
    except Exception:
        log.exception("Email alert failed; the message is saved in site_messages")


@app.post("/api/site-message")
def receive(data: SiteMessage, request: Request, tasks: BackgroundTasks):
    if data.url:
        return {"ok": True}
    check_rate(request.client.host if request.client else "unknown")
    row = data.model_dump(exclude={"url"})
    row["created_at"] = datetime.now(timezone.utc).replace(tzinfo=None)
    with engine.begin() as db:
        db.execute(messages.insert().values(**row))
    tasks.add_task(send_alert, row)
    return {"ok": True}


@app.get("/")
def home():
    return FileResponse(Path(__file__).with_name("index.html"))
