"""Board-only, draft-first review ledger: stage locally, decide once, never write to a provider.

Storage: a private SQLite ledger at ``<tower-root>/review/ledger.sqlite3`` (outside ``floors/`` so room exports never carry it).
  drafts   immutable (draft_id, revision) snapshots: base, payload, diff, checks, hashes, digest
  current  one row per draft: live revision, state, the single hold reason
  consents one-use approval nonces bound to (draft, revision, digest), short expiry, revocable
  effects  unique effect keys claimed atomically with the consent; receipts recorded against them
  events   append-only history (UPDATE/DELETE abort via triggers)
  control  pause switch, last Stage once day

Stage once: ``<tower-root>/review/queue/*.json`` holds frozen stage bodies. One owner click runs a single synchronous pass
(at most 3 cards, 15 minutes), moves each file to ``queue/staged`` or ``queue/failed`` and returns. No timer, thread,
retry or later run: a missed pass waits for the next close. One pass per UTC day.

Rules enforced here (not in the browser):
  * Staging writes local data only. Provider writes are disabled: the only approvable verb is ``approve_package``,
    which unlocks copy/export of the exact reviewed package. Nothing is uploaded, nothing is "published".
  * The base (current listing or verified absence) is read server-side through the read adapter. Without a verified,
    fresh base the draft is held (``unverified``). Remote IDs are never fabricated: local draft ID, provider draft ID
    and receipt ID are distinct fields and the provider ones come only from the owner's manual receipt.
  * Approval needs the displayed digest + revision + an unexpired, unused consent nonce. Edits (new revision) and Pause
    revoke outstanding consents. The consent is consumed and the effect key claimed in one transaction, so a double
    click or replay gets 409.
"""
from __future__ import annotations
import hashlib, json, re, secrets, sqlite3, time
from pathlib import Path
from .connectors import ReadAdapter, FRESH_S, upwork_verdict

KINDS = ("project_catalog", "listing")
DESTINATIONS = {("upwork", "project_catalog")}
VERBS = ("approve_package",)                      # copy/export unlock only; provider draft/submit verbs are not offered
PROVIDER_WRITES_ENABLED = False
CONSENT_TTL_S = 300
DAILY_APPROVALS = 1
RECEIPT_OUTCOMES = ("provider_draft_saved", "submitted", "unknown")
CURRENCIES = ("USD",)
STAGE_ONCE_MAX_CARDS = 3
STAGE_ONCE_BUDGET_S = 15 * 60
STAGE_ONCE_MAX_BYTES = 256 * 1024
UP = "mcp__codex_apps__upwork_upwork__"

_SECRET = re.compile(r"(sk-[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{20,}|xox[abpr]-[A-Za-z0-9-]{10,}|"
                     r"-----BEGIN [A-Z ]*PRIVATE KEY|Bearer\s+[A-Za-z0-9._-]{20,}|(?i:api[_-]?key|secret|password|token)\s*[:=]\s*\S{8,})")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_REDACT_KEYS = {"id", "account_id", "user_id", "email", "freelancer_id", "uid"}

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS drafts(draft_id TEXT, revision INTEGER, kind TEXT, title TEXT, target TEXT, verb TEXT,
  base TEXT, payload TEXT, diff TEXT, checks TEXT, evidence TEXT, cost TEXT, base_sha256 TEXT, payload_sha256 TEXT,
  digest TEXT, created_at REAL, PRIMARY KEY(draft_id, revision));
CREATE TABLE IF NOT EXISTS current(draft_id TEXT PRIMARY KEY, revision INTEGER, state TEXT, hold_reason TEXT, updated_at REAL);
CREATE TABLE IF NOT EXISTS consents(nonce TEXT PRIMARY KEY, draft_id TEXT, revision INTEGER, digest TEXT, verb TEXT,
  expires_at REAL, consumed_at REAL, revoked INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS effects(effect_key TEXT PRIMARY KEY, draft_id TEXT, revision INTEGER, verb TEXT, state TEXT,
  digest TEXT, provider_draft_id TEXT, receipt_id TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, draft_id TEXT, revision INTEGER, kind TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS evidence(seq INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, cards TEXT);
CREATE TABLE IF NOT EXISTS control(key TEXT PRIMARY KEY, value TEXT);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS drafts_no_update BEFORE UPDATE ON drafts BEGIN SELECT RAISE(ABORT, 'draft revisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS drafts_no_delete BEFORE DELETE ON drafts BEGIN SELECT RAISE(ABORT, 'draft revisions are immutable'); END;
"""


class ReviewError(ValueError):
    def __init__(self, msg, status=400):
        super().__init__(msg); self.status = status


def canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha(obj):
    return hashlib.sha256(canon(obj).encode()).hexdigest()


def flatten(obj, prefix=""):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            out.update(flatten(v, f"{prefix}.{k}" if prefix else str(k)))
        return out or ({prefix: {}} if prefix else {})
    if isinstance(obj, list):
        out = {}
        for i, v in enumerate(obj):
            out.update(flatten(v, f"{prefix}.{i}" if prefix else str(i)))
        return out or ({prefix: []} if prefix else {})
    return {prefix: obj}


def diff(before, after):
    """Field-level differences, removals included, in stable order."""
    a, b = flatten(before or {}), flatten(after or {})
    rows = []
    for k in sorted(set(a) | set(b)):
        if k not in a: rows.append({"field": k, "op": "add", "before": None, "after": b[k]})
        elif k not in b: rows.append({"field": k, "op": "remove", "before": a[k], "after": None})
        elif a[k] != b[k]: rows.append({"field": k, "op": "change", "before": a[k], "after": b[k]})
    return rows


def redact(obj):
    if isinstance(obj, dict):
        return {k: (("…" + str(v)[-4:]) if k in _REDACT_KEYS and v not in (None, "") else redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    return obj


def _validate_catalog(p):
    errs = []
    def s(key, lo=1, hi=5000):
        v = p.get(key)
        if not isinstance(v, str) or not lo <= len(v.strip()) <= hi: errs.append(f"{key}: text of {lo}-{hi} characters required")
    s("title", 5, 75); s("category", 2, 120); s("scope", 20, 5000)
    tiers = p.get("tiers")
    if not isinstance(tiers, list) or not 1 <= len(tiers) <= 3:
        errs.append("tiers: 1-3 tiers required")
    else:
        for i, t in enumerate(tiers):
            if not isinstance(t, dict): errs.append(f"tiers.{i}: object required"); continue
            price = t.get("price")
            if isinstance(price, bool) or not isinstance(price, (int, float)) or not 5 <= price <= 10000: errs.append(f"tiers.{i}.price: 5-10000 required")
            if t.get("currency") not in CURRENCIES: errs.append(f"tiers.{i}.currency: one of {CURRENCIES}")
            d = t.get("delivery_days")
            if isinstance(d, bool) or not isinstance(d, int) or not 1 <= d <= 90: errs.append(f"tiers.{i}.delivery_days: 1-90 required")
            r = t.get("revisions")
            if isinstance(r, bool) or not isinstance(r, int) or not 0 <= r <= 10: errs.append(f"tiers.{i}.revisions: 0-10 required")
            if not isinstance(t.get("name"), str) or not t["name"].strip(): errs.append(f"tiers.{i}.name required")
    if not isinstance(p.get("requirements"), list) or not all(isinstance(x, str) for x in p["requirements"]): errs.append("requirements: list of text required")
    faq = p.get("faq", [])
    if not isinstance(faq, list) or not all(isinstance(x, dict) and isinstance(x.get("q"), str) and isinstance(x.get("a"), str) for x in faq): errs.append("faq: list of {q, a}")
    gal = p.get("gallery", [])
    if not isinstance(gal, list) or not all(isinstance(x, dict) and _HEX64.match(str(x.get("sha256", ""))) for x in gal): errs.append("gallery: items need a sha256")
    return errs


class Review:
    def __init__(self, root, adapter=None, clock=time.time, workspace=lambda: {"ok": True, "why": ""}):
        self.dir = Path(root) / "review"; self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "ledger.sqlite3"; self.clock = clock; self.workspace = workspace
        self.adapter = adapter or ReadAdapter(root, clock=clock)
        with self._db() as db:
            db.executescript(SCHEMA)
            # crash after claim: an effect still 'claimed' is Unknown until read back by ID. Never replayed.
            for (k, d, r) in db.execute("SELECT effect_key, draft_id, revision FROM effects WHERE state='claimed'").fetchall():
                db.execute("UPDATE effects SET state='unknown' WHERE effect_key=?", (k,))
                self._event(db, d, r, "effect_unknown_after_restart", {"effect_key": k})
        try: self.path.chmod(0o600)
        except OSError: pass

    def _db(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.execute("PRAGMA busy_timeout=10000")
        return _Tx(db)

    def _event(self, db, draft_id, revision, kind, detail=None):
        db.execute("INSERT INTO events(at, draft_id, revision, kind, detail) VALUES(?,?,?,?,?)",
                   (self.clock(), draft_id, revision, kind, canon(detail or {})))

    # ---- control
    def paused(self, db=None):
        if db is None:
            with self._db() as db: return self.paused(db)
        row = db.execute("SELECT value FROM control WHERE key='paused'").fetchone()
        return bool(row and row[0] == "1")

    def pause(self, on=True):
        with self._db() as db:
            db.begin()
            db.execute("INSERT INTO control(key, value) VALUES('paused', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", ("1" if on else "0",))
            n = 0
            if on:
                n = db.execute("UPDATE consents SET revoked=1 WHERE consumed_at IS NULL AND revoked=0").rowcount
            self._event(db, None, None, "pause" if on else "resume", {"revoked_consents": n})
            db.commit()
        return {"paused": bool(on), "revoked_consents": n}

    # ---- reads
    def refresh(self):
        cards = self.adapter.refresh_all()
        with self._db() as db:
            db.execute("INSERT INTO evidence(at, cards) VALUES(?,?)", (self.clock(), canon(cards)))
        return cards

    def _last_cards(self, db):
        row = db.execute("SELECT at, cards FROM evidence ORDER BY seq DESC LIMIT 1").fetchone()
        return (row[0], json.loads(row[1])) if row else (None, [])

    def _base(self, kind, title, listing_id, account_alias):
        """Snapshot the current listing, or verify its absence, through the read adapter. Never trusted from the client."""
        acct = self.adapter.read("upwork", UP + "list_accounts")
        v = upwork_verdict(acct)
        base = {"state": "unknown", "verified": False, "sampled_at": acct["sampled_at"], "listing_id": listing_id,
                "snapshot": {}, "similar_titles": [], "why": v["why"], "provider_revision": None}
        if not v["ok"]:
            return base
        alias = acct["fields"]["accounts"][0].get("alias")
        if account_alias != alias:
            base["why"] = "target account does not match the connected Upwork account"; return base
        if listing_id:
            card = self.adapter.read("upwork", UP + "get_freelancer_work", {"action": "get_catalog_item", "item_id": str(listing_id)})
            item = card["fields"].get("item") if card["status"] == "ok" else None
            if not isinstance(item, dict) or str(item.get("id")) != str(listing_id):
                base["why"] = f"listing {listing_id} could not be read back ({card['reason'] or card['status']})"; return base
            base.update(state="listing", verified=True, sampled_at=card["sampled_at"], why="",
                        snapshot={k: v for k, v in item.items() if k not in ("id", "revision")}, provider_revision=item.get("revision"))
            return base
        card = self.adapter.read("upwork", UP + "get_freelancer_work", {"action": "list_catalog"})
        if card["status"] != "ok":
            base["why"] = f"catalog list {card['status']} ({card['reason']})"; return base
        items = card["fields"].get("items") or []
        norm = lambda s: re.sub(r"[^a-z0-9]+", " ", str(s).lower()).strip()
        words = set(norm(title).split())
        base["similar_titles"] = [i.get("title") for i in items if words and len(words & set(norm(i.get("title")).split())) / len(words) >= 0.6]
        base.update(state="absent", verified=True, sampled_at=card["sampled_at"], why="")
        return base

    # ---- stage
    def stage(self, body):
        ws = self.workspace()
        if not ws["ok"]: raise ReviewError(f"workspace not pinned: {ws['why']}", 409)
        kind = body.get("kind")
        if kind not in KINDS: raise ReviewError(f"kind must be one of {KINDS}")
        payload = body.get("payload")
        if not isinstance(payload, dict): raise ReviewError("payload must be an object")
        target = body.get("target") or {}
        if not isinstance(target, dict) or set(target) - {"provider", "surface", "account_alias"}:
            raise ReviewError("target takes provider, surface and account_alias only")
        evidence = body.get("evidence") or []
        cost = body.get("cost") or {"paid_calls": 0, "usd": 0}
        if not isinstance(evidence, list) or not isinstance(cost, dict): raise ReviewError("evidence must be a list and cost an object")
        draft_id = body.get("draft_id")
        title = str(payload.get("title") or body.get("title") or "")[:120]
        now = self.clock()
        with self._db() as db:
            if self.paused(db): raise ReviewError("Board is paused: staging is blocked", 423)
        base = self._base(kind, title, body.get("listing_id"), target.get("account_alias"))

        checks = []
        def check(name, ok, why=""): checks.append({"name": name, "ok": bool(ok), "detail": "" if ok else why})
        errs = _validate_catalog(payload) if kind == "project_catalog" else ([] if title.strip() and isinstance(payload.get("body"), str) else ["listing needs title and body"])
        check("fields", not errs, "; ".join(errs[:4]))
        check("destination", (target.get("provider"), target.get("surface")) in DESTINATIONS, "destination is not on the allowlist")
        check("secrets", not _SECRET.search(canon(payload)), "package contains something that looks like a secret")
        rights = payload.get("rights") if isinstance(payload.get("rights"), dict) else {}
        check("rights", rights.get("owner_confirmed") is True and all(g.get("rights_ok") is True for g in payload.get("gallery", []) if isinstance(g, dict)),
              "rights not confirmed for package or gallery")
        check("evidence", any(isinstance(e, dict) and e.get("source") and e.get("ref") for e in evidence), "no source evidence linked")
        check("cost", cost.get("paid_calls", 0) == 0 and not cost.get("usd"), "paid calls are not allowed today")
        check("base_verified", base["verified"], f"unverified: {base['why']}")
        check("fresh", base["verified"] and now - base["sampled_at"] <= FRESH_S, "source snapshot is stale")
        check("duplicate", not base["similar_titles"], f"similar existing listing(s): {base['similar_titles'][:3]}")

        verb = "approve_package"
        rows = diff(base["snapshot"], payload)
        base_sha, payload_sha = sha(base), sha(payload)
        with self._db() as db:
            db.begin()
            if self.paused(db): db.rollback(); raise ReviewError("Board is paused: staging is blocked", 423)
            if draft_id:
                cur = db.execute("SELECT revision, state FROM current WHERE draft_id=?", (draft_id,)).fetchone()
                if cur is None: db.rollback(); raise ReviewError("unknown draft", 404)
                if cur[1] in ("rejected", "approved"): db.rollback(); raise ReviewError(f"draft is {cur[1]}; stage a new draft", 409)
                revision = cur[0] + 1
                n = db.execute("UPDATE consents SET revoked=1 WHERE draft_id=? AND consumed_at IS NULL AND revoked=0", (draft_id,)).rowcount
                if n: self._event(db, draft_id, cur[0], "consent_revoked_by_edit", {"count": n})
            else:
                draft_id, revision = "local-" + secrets.token_hex(8), 1
            digest = sha({"draft_id": draft_id, "revision": revision, "kind": kind, "target": target, "verb": verb,
                          "payload_sha256": payload_sha, "base_sha256": base_sha, "provider_revision": base["provider_revision"],
                          "gallery": [g.get("sha256") for g in payload.get("gallery", []) if isinstance(g, dict)]})
            failing = [c for c in checks if not c["ok"]]
            state = "held" if failing else "eligible"
            reason = failing[0]["detail"] if failing else None
            db.execute("INSERT INTO drafts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (draft_id, revision, kind, title, canon(target), verb, canon(base), canon(payload), canon(rows), canon(checks),
                        canon(evidence), canon(cost), base_sha, payload_sha, digest, now))
            db.execute("INSERT INTO current VALUES(?,?,?,?,?) ON CONFLICT(draft_id) DO UPDATE SET revision=excluded.revision, "
                       "state=excluded.state, hold_reason=excluded.hold_reason, updated_at=excluded.updated_at",
                       (draft_id, revision, state, reason, now))
            self._event(db, draft_id, revision, "staged", {"state": state, "payload_sha256": payload_sha, "base_sha256": base_sha})
            db.commit()
        return {"draft_id": draft_id, "revision": revision, "base_sha256": base_sha, "payload_sha256": payload_sha,
                "digest": digest, "checks": checks, "state": state, "hold_reason": reason,
                "provider_draft_id": None, "preview_id": None, "receipt_id": None}

    # ---- read one
    def get(self, draft_id):
        with self._db() as db:
            cur = db.execute("SELECT revision, state, hold_reason FROM current WHERE draft_id=?", (draft_id,)).fetchone()
            if cur is None: raise ReviewError("unknown draft", 404)
            d = self._draft(db, draft_id, cur[0])
            eff = db.execute("SELECT effect_key, verb, state, provider_draft_id, receipt_id, created_at FROM effects WHERE draft_id=? ORDER BY created_at",
                             (draft_id,)).fetchall()
            paused = self.paused(db)
        base = d["base"]
        fresh = base["verified"] and self.clock() - base["sampled_at"] <= FRESH_S
        state = cur[1]
        if state == "eligible" and not fresh: state, reason = "held", "source snapshot is stale"
        else: reason = cur[2]
        return {"draft_id": draft_id, "revision": cur[0], "state": state, "hold_reason": reason, "kind": d["kind"], "title": d["title"],
                "target": redact(d["target"]), "action": d["verb"], "provider_writes": PROVIDER_WRITES_ENABLED,
                "source": redact({k: base[k] for k in ("state", "verified", "sampled_at", "similar_titles", "provider_revision")} | {"snapshot": base["snapshot"]}),
                "evidence": redact(d["evidence"]), "diff": d["diff"], "checks": d["checks"], "cost": d["cost"],
                "base_sha256": d["base_sha256"], "payload_sha256": d["payload_sha256"], "digest": d["digest"],
                "eligible": state == "eligible" and not paused, "paused": paused, "consent_ttl_s": CONSENT_TTL_S,
                "provider_draft_id": next((e[3] for e in eff if e[3]), None), "preview_id": None,
                "receipt_id": next((e[4] for e in eff if e[4]), None),
                "effects": [{"effect_key": e[0], "verb": e[1], "state": e[2], "provider_draft_id": e[3], "receipt_id": e[4], "at": e[5]} for e in eff]}

    def _draft(self, db, draft_id, revision):
        r = db.execute("SELECT kind, title, target, verb, base, payload, diff, checks, evidence, cost, base_sha256, payload_sha256, digest "
                       "FROM drafts WHERE draft_id=? AND revision=?", (draft_id, revision)).fetchone()
        keys = ("kind", "title", "target", "verb", "base", "payload", "diff", "checks", "evidence", "cost", "base_sha256", "payload_sha256", "digest")
        d = dict(zip(keys, r))
        for k in ("target", "base", "payload", "diff", "checks", "evidence", "cost"): d[k] = json.loads(d[k])
        return d

    # ---- consent + decision
    def consent(self, draft_id, body):
        """Issue a one-use nonce for the exact revision/digest the operator is looking at."""
        info = self.get(draft_id)
        if body.get("revision") != info["revision"] or body.get("digest") != info["digest"]:
            raise ReviewError("revision or digest no longer matches; reload the draft", 409)
        if info["paused"]: raise ReviewError("Board is paused", 423)
        if not info["eligible"]: raise ReviewError(f"draft is not eligible: {info['hold_reason'] or info['state']}", 409)
        verb = body.get("verb", "approve_package")
        if verb not in VERBS: raise ReviewError(f"verb {verb!r} is not offered", 403)
        nonce, exp = secrets.token_urlsafe(24), self.clock() + CONSENT_TTL_S
        with self._db() as db:
            db.execute("INSERT INTO consents(nonce, draft_id, revision, digest, verb, expires_at) VALUES(?,?,?,?,?,?)",
                       (nonce, draft_id, info["revision"], info["digest"], verb, exp))
        return {"nonce": nonce, "expires_at": exp, "revision": info["revision"], "digest": info["digest"], "verb": verb}

    def decide(self, draft_id, body, owner="owner"):
        decision = body.get("decision")
        if decision not in ("hold", "reject", *VERBS):
            raise ReviewError("decision must be hold, reject or approve_package (no generic execute)", 403)
        now = self.clock()
        with self._db() as db:
            db.begin()
            cur = db.execute("SELECT revision, state FROM current WHERE draft_id=?", (draft_id,)).fetchone()
            if cur is None: db.rollback(); raise ReviewError("unknown draft", 404)
            revision, state = cur
            if state in ("rejected", "approved"): db.rollback(); raise ReviewError(f"draft already {state}", 409)
            if decision == "hold":
                reason = str(body.get("reason") or "held by owner")[:200]
                db.execute("UPDATE current SET state='held', hold_reason=?, updated_at=? WHERE draft_id=?", (reason, now, draft_id))
                db.execute("UPDATE consents SET revoked=1 WHERE draft_id=? AND consumed_at IS NULL", (draft_id,))
                self._event(db, draft_id, revision, "hold", {"reason": reason, "by": owner}); db.commit()
                return {"draft_id": draft_id, "revision": revision, "state": "held", "hold_reason": reason}
            if body.get("revision") != revision: db.rollback(); raise ReviewError("stale revision", 409)
            if decision == "reject":
                db.execute("UPDATE current SET state='rejected', hold_reason=NULL, updated_at=? WHERE draft_id=?", (now, draft_id))
                db.execute("UPDATE consents SET revoked=1 WHERE draft_id=? AND consumed_at IS NULL", (draft_id,))
                self._event(db, draft_id, revision, "reject", {"by": owner}); db.commit()
                return {"draft_id": draft_id, "revision": revision, "state": "rejected"}
            # approve_package
            if self.paused(db): db.rollback(); raise ReviewError("Board is paused", 423)
            ws = self.workspace()
            if not ws["ok"]: db.rollback(); raise ReviewError(f"workspace not pinned: {ws['why']}", 409)
            d = self._draft(db, draft_id, revision)
            if state != "eligible": db.rollback(); raise ReviewError("draft is not eligible", 409)
            if now - d["base"]["sampled_at"] > FRESH_S: db.rollback(); raise ReviewError("source snapshot is stale; refresh and restage", 409)
            if body.get("digest") != d["digest"]: db.rollback(); raise ReviewError("digest does not match the reviewed revision", 409)
            day0 = now - (now % 86400)
            if db.execute("SELECT COUNT(*) FROM effects WHERE created_at>=?", (day0,)).fetchone()[0] >= DAILY_APPROVALS:
                db.rollback(); raise ReviewError("today's decision is already made; defer to tomorrow", 429)
            n = db.execute("UPDATE consents SET consumed_at=? WHERE nonce=? AND draft_id=? AND revision=? AND digest=? AND verb=? "
                           "AND consumed_at IS NULL AND revoked=0 AND expires_at>=?",
                           (now, str(body.get("nonce") or ""), draft_id, revision, d["digest"], decision, now)).rowcount
            if n != 1: db.rollback(); raise ReviewError("consent is missing, expired, revoked or already used", 409)
            key = f"{draft_id}:{revision}:{decision}"
            try:
                db.execute("INSERT INTO effects(effect_key, draft_id, revision, verb, state, digest, created_at) VALUES(?,?,?,?,?,?,?)",
                           (key, draft_id, revision, decision, "export_unlocked", d["digest"], now))
            except sqlite3.IntegrityError:
                db.rollback(); raise ReviewError("already decided", 409)
            db.execute("UPDATE current SET state='approved', hold_reason=NULL, updated_at=? WHERE draft_id=?", (now, draft_id))
            self._event(db, draft_id, revision, "approve_package", {"by": owner, "effect_key": key, "digest": d["digest"]})
            db.commit()
        return {"draft_id": draft_id, "revision": revision, "state": "approved", "effect_key": key,
                "effect": "export_unlocked", "provider_writes": PROVIDER_WRITES_ENABLED,
                "package": d["payload"], "package_sha256": d["payload_sha256"],
                "next": "Enter these fields in Upwork Project Catalog yourself, save the provider draft, then record its ID here."}

    def receipt(self, draft_id, body):
        """Owner-recorded outcome of the manual provider step. Only provider evidence moves past Submitted."""
        key, outcome = body.get("effect_key"), body.get("outcome")
        if outcome not in RECEIPT_OUTCOMES: raise ReviewError(f"outcome must be one of {RECEIPT_OUTCOMES}")
        ref = str(body.get("provider_ref") or "").strip()[:200] or None
        with self._db() as db:
            db.begin()
            row = db.execute("SELECT revision, state FROM effects WHERE effect_key=? AND draft_id=?", (key, draft_id)).fetchone()
            if row is None: db.rollback(); raise ReviewError("unknown effect", 404)
            state = outcome if (ref or outcome == "unknown") else "manual_reconciliation_hold"
            rid = ("rcpt-" + secrets.token_hex(6)) if outcome == "submitted" and ref else None
            db.execute("UPDATE effects SET state=?, provider_draft_id=COALESCE(?, provider_draft_id), receipt_id=COALESCE(?, receipt_id) WHERE effect_key=?",
                       (state, ref if outcome == "provider_draft_saved" else None, rid, key))
            self._event(db, draft_id, row[0], "receipt", {"effect_key": key, "outcome": outcome, "state": state, "provider_ref": ref})
            db.commit()
        return {"effect_key": key, "state": state, "receipt_id": rid}

    # ---- Stage once (close of day): one bounded local pass over frozen queue files, then exit
    def queue_dir(self):
        return self.dir / "queue"

    def queue(self):
        q = self.queue_dir()
        return sorted(f.name for f in q.glob("*.json") if f.is_file() and not f.is_symlink()) if q.is_dir() else []

    def stage_once(self):
        now = self.clock(); day = str(int(now // 86400))
        ws = self.workspace()
        if not ws["ok"]: raise ReviewError(f"workspace not pinned: {ws['why']}", 409)
        with self._db() as db:
            db.begin()
            if self.paused(db): db.rollback(); raise ReviewError("Board is paused: Stage once is blocked", 423)
            row = db.execute("SELECT value FROM control WHERE key='stage_once_day'").fetchone()
            if row and row[0] == day: db.rollback(); raise ReviewError("Stage once already ran today; the next pass waits for the next close", 429)
            db.execute("INSERT INTO control(key, value) VALUES('stage_once_day', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (day,))
            names = self.queue()
            self._event(db, None, None, "stage_once_start", {"queued": len(names), "cap": STAGE_ONCE_MAX_CARDS})
            db.commit()
        q = self.queue_dir(); done, failed = q / "staged", q / "failed"
        # freeze: read every input this pass will use before staging any of them
        frozen = []
        for name in names[:STAGE_ONCE_MAX_CARDS]:
            f = q / name
            try:
                raw = f.read_bytes()
                if len(raw) > STAGE_ONCE_MAX_BYTES: raise ValueError("file is larger than 256 KiB")
                body = json.loads(raw)
                if not isinstance(body, dict): raise ValueError("file must hold one JSON object")
                frozen.append((name, hashlib.sha256(raw).hexdigest(), body, None))
            except (OSError, ValueError) as e:
                frozen.append((name, None, None, str(e)[:200]))
        results, stopped = [], None
        for name, digest, body, err in frozen:
            if self.clock() - now > STAGE_ONCE_BUDGET_S: stopped = "15-minute budget used"; break
            if self.paused(): stopped = "paused during the pass"; break
            r = {"file": name, "sha256": digest}
            if err is None:
                try:
                    body.pop("draft_id", None)          # queue files always open a new draft; edits happen on screen
                    st = self.stage(body)
                    r.update(draft_id=st["draft_id"], revision=st["revision"], state=st["state"], hold_reason=st["hold_reason"])
                except ReviewError as e:
                    err = str(e)
            dest = done if err is None else failed
            if err is not None: r.update(state="failed", error=err)
            dest.mkdir(parents=True, exist_ok=True)
            try: (q / name).replace(dest / name)
            except OSError as e: r["move_error"] = str(e)[:200]
            results.append(r)
        left = len(self.queue())
        with self._db() as db:
            self._event(db, None, None, "stage_once_end", {"results": results, "stopped": stopped, "left_in_queue": left})
        return {"ran_at": now, "results": results, "stopped": stopped, "left_in_queue": left, "cap": STAGE_ONCE_MAX_CARDS,
                "budget_s": STAGE_ONCE_BUDGET_S, "next": "Results stay parked until the morning review."}

    # ---- read back the owner-saved provider draft and compare it with the approved package (read only)
    def readback(self, draft_id, body):
        key = body.get("effect_key")
        with self._db() as db:
            row = db.execute("SELECT revision, state, provider_draft_id FROM effects WHERE effect_key=? AND draft_id=?", (key, draft_id)).fetchone()
            if row is None: raise ReviewError("unknown effect", 404)
            revision, state, pid = row
            if not pid: raise ReviewError("no provider draft ID recorded yet; file a provider_draft_saved receipt first", 409)
            d = self._draft(db, draft_id, revision)
        card = self.adapter.read("upwork", UP + "get_freelancer_work", {"action": "get_catalog_item", "item_id": str(pid)})
        item = card["fields"].get("item") if card["status"] == "ok" else None
        if not isinstance(item, dict) or str(item.get("id")) != str(pid):
            result = {"match": None, "why": f"provider draft {pid} could not be read back ({card['reason'] or card['status']})"}
        else:
            got = {k: v for k, v in item.items() if k not in ("id", "revision")}
            got_sha = sha(got)
            rows = [r for r in diff(d["payload"], got)]
            result = {"match": got_sha == d["payload_sha256"], "readback_sha256": got_sha, "package_sha256": d["payload_sha256"],
                      "provider_revision": item.get("revision"), "differences": rows[:50], "why": ""}
            if not result["match"]: result["why"] = "provider draft differs from the approved package"
        with self._db() as db:
            self._event(db, draft_id, revision, "readback", {"effect_key": key, "provider_draft_id": pid,
                        "match": result["match"], "readback_sha256": result.get("readback_sha256")})
        return {"effect_key": key, "provider_draft_id": pid, "state": state, **result}

    # ---- today
    def today(self):
        with self._db() as db:
            rows = db.execute("SELECT draft_id, revision, state, hold_reason, updated_at FROM current ORDER BY updated_at").fetchall()
            at, cards = self._last_cards(db)
            paused = self.paused(db)
            pending = db.execute("SELECT effect_key, draft_id, state FROM effects WHERE state IN ('unknown','manual_reconciliation_hold','export_unlocked','provider_draft_saved')").fetchall()
            now = self.clock(); day0 = now - (now % 86400)
            used = db.execute("SELECT COUNT(*) FROM effects WHERE created_at>=?", (day0,)).fetchone()[0]
            sd = db.execute("SELECT value FROM control WHERE key='stage_once_day'").fetchone(); stage_day = sd[0] if sd else None
            titles = {r[0]: db.execute("SELECT title FROM drafts WHERE draft_id=? AND revision=?", (r[0], r[1])).fetchone()[0] for r in rows}
        priority = None; held = []
        for d, rev, st, why, _ in rows:
            if st == "eligible" and priority is None:
                info = self.get(d)
                if info["state"] == "eligible": priority = info; continue
                st, why = info["state"], info["hold_reason"]
            if st in ("eligible", "held"):
                held.append({"draft_id": d, "revision": rev, "title": titles[d], "reason": why or "waiting behind today's priority"})
        return {"paused": paused, "workspace": self.workspace(), "priority": priority, "held": held,
                "pending_reconciliation": [{"effect_key": k, "draft_id": d, "state": s} for k, d, s in pending],
                "evidence": {"refreshed_at": at, "cards": redact(cards)},
                "limits": {"decisions_today": used, "max_decisions": DAILY_APPROVALS, "paid_calls": 0},
                "stage_once": {"queued": len(self.queue()), "ran_today": stage_day == str(int(now // 86400)), "cap": STAGE_ONCE_MAX_CARDS},
                "provider_writes": PROVIDER_WRITES_ENABLED}

    def events(self, draft_id=None):
        with self._db() as db:
            q = "SELECT seq, at, draft_id, revision, kind, detail FROM events" + (" WHERE draft_id=?" if draft_id else "") + " ORDER BY seq"
            return [{"seq": s, "at": a, "draft_id": d, "revision": r, "kind": k, "detail": json.loads(x)}
                    for s, a, d, r, k, x in db.execute(q, (draft_id,) if draft_id else ())]


class _Tx:
    """Context manager around one connection with explicit BEGIN IMMEDIATE / COMMIT."""
    def __init__(self, db): self.db = db; self._open = False
    def __enter__(self): return self
    def __exit__(self, et, e, tb):
        if self._open: self.db.execute("ROLLBACK")
        self.db.close()
    def begin(self): self.db.execute("BEGIN IMMEDIATE"); self._open = True
    def commit(self): self.db.execute("COMMIT"); self._open = False
    def rollback(self):
        if self._open: self.db.execute("ROLLBACK"); self._open = False
    def execute(self, *a): return self.db.execute(*a)
    def executescript(self, s): return self.db.executescript(s)
