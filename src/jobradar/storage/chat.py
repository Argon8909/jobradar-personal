"""Persist protocol messages inside the approved messages.content TEXT field."""

import json

class ChatHistory:
    def __init__(self, manager):
        self.manager = manager

    def append(self, messages, context_id, *, model_replay=True):
        with self.manager.database.transaction() as db:
            session=self.manager._session(db)
            scope=self._scope(db,session,context_id)
            if context_id is not None:
                self.manager._owned_context(db, context_id)
            for message in messages:
                db.execute("INSERT INTO messages(user_id,session_id,context_id,role,content) VALUES (?,?,?,?,?)",
                           (self.manager.user_id, self.manager.session_id, context_id, message["role"],
                            json.dumps({"format":"jobradar.chat.v1","message":message,"scope":scope,"model_replay":model_replay}, ensure_ascii=False)))

    def _scope(self,db,session,context_id):
        context=self.manager._owned_context(db,context_id) if context_id is not None else None
        profile=db.execute("SELECT revision FROM user_profiles WHERE id=?",(context["profile_id"],)).fetchone() if context else None
        return {"session_id":self.manager.session_id,"context_id":context_id,"epoch":session["updated_at"],
                "criteria_revision":context["criteria_revision"] if context else None,
                "profile_revision":profile[0] if profile else None}

    def model_messages(self,token_budget=4096):
        from jobradar.dialogue.history import select_turns
        with self.manager.database.connection() as db:
            session=self.manager._session(db)
            scope=self._scope(db,session,session["active_context_id"])
            rows=db.execute("SELECT role,content FROM messages WHERE user_id=? AND session_id=? "
                            "AND role IN ('user','assistant') ORDER BY id DESC LIMIT 240",
                            (self.manager.user_id,self.manager.session_id)).fetchall()
        messages=[]
        for row in rows:
            try:envelope=json.loads(row["content"])
            except (TypeError,ValueError):break
            if not isinstance(envelope,dict) or envelope.get("format")!="jobradar.chat.v1" or envelope.get("scope")!=scope:
                break  # Legacy/other epoch/revision is visible in the UI, never guessed into LLM scope.
            if not envelope.get("model_replay",True):break
            message=envelope.get("message",{})
            if (isinstance(message,dict) and message.get("role")==row["role"]
                    and isinstance(message.get("content"),str) and message["content"]):
                messages.append({"role":message["role"],"content":message["content"]})
        return select_turns(list(reversed(messages)),token_budget)

    def read(self, limit=60):
        with self.manager.database.transaction() as db:
            self.manager._session(db)
            rows = db.execute("SELECT role,content FROM messages WHERE user_id=? ORDER BY id DESC LIMIT ?",
                              (self.manager.user_id, limit)).fetchall()
        result = []
        for row in reversed(rows):
            try:
                envelope = json.loads(row["content"])
            except (ValueError, TypeError):
                envelope = None
            message = (envelope["message"] if isinstance(envelope, dict)
                       and envelope.get("format") == "jobradar.chat.v1"
                       else {"role":row["role"], "content":row["content"]})
            result.append(message)
        return result

    def dialogue_messages(self, limit=60):
        # Past tool calls stay in storage for inspection. Only conversational text
        # is replayed, so a crash/truncated history cannot leave orphan tool IDs.
        return [{"role": m["role"], "content":m["content"]} for m in self.read(limit)
                if m["role"] in ("user", "assistant") and m.get("content")]

    def public_page(self, *, before_id=None, limit=50):
        """Return chronological text messages; never expose tool protocol to the UI."""
        with self.manager.database.transaction() as db:
            self.manager._session(db)
            rows = db.execute(
                "SELECT id,role,content,context_id,created_at FROM messages "
                "WHERE user_id=? AND role IN ('user','assistant') AND (? IS NULL OR id<?) "
                "ORDER BY id DESC LIMIT ?",
                (self.manager.user_id, before_id, before_id, limit + 1),
            ).fetchall()
        has_more = len(rows) > limit
        selected = rows[:limit]
        messages = []
        for row in reversed(selected):
            try:
                envelope = json.loads(row["content"])
            except (ValueError, TypeError):
                envelope = None
            message = (envelope.get("message", {}) if isinstance(envelope, dict)
                       and envelope.get("format") == "jobradar.chat.v1"
                       else {"content":row["content"]})
            if isinstance(message.get("content"), str) and message["content"]:
                messages.append({"id":row["id"], "role":row["role"], "content":message["content"],
                                 "context_id":row["context_id"], "created_at":row["created_at"]})
        return {"messages":messages, "has_more":has_more,
                "next_before":selected[-1]["id"] if has_more else None}
